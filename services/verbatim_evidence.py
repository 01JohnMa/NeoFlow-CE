"""逐字字段核对：提名的字段是不是真的每次都照抄原文，看这个模板跑过的结果。只读，不落库。

提名（verbatim_proposals）只看字段说明，会多选：说明写着「按原文完整提取」的字段，在有的文档里
仍要从几处归纳。所以提名之后再核对：至少 MIN_DOCUMENTS 份不同内容的文档、共 MIN_RUNS 次结果，
每次都是原文中连续的一段，而且通常够长，才建议标记。

不算数的结果：
- 同一份文件重复提交（按内容哈希只算一份文档，每份最多取 _RUNS_PER_DOCUMENT 次）；
- 当时的字段说明和现在不同（说明变了，模型的写法可能也变了）；
- 当时已标记逐字（结果本来就是从原文切出来的，拿它证明自己没有意义）；
- 字段没有值。
"""

from collections import defaultdict
from statistics import median
from typing import Any, Dict, List, Mapping, Tuple

from services.base import run_sync
from services.configuration_service import configuration_service
from services.extract_prompt import VERBATIM_MARKER
from services.extract_service import _range_source
from services.field_matching import _pointer
from services.result_service import PARSE_SAMPLE_KEY, result_service
from services.supabase_service import supabase_service
from services.template_results import _result_data

MIN_DOCUMENTS = 3
# 同一份文档这次照抄、下次归纳的字段确实有，每份只看一次很容易碰巧全过。
MIN_RUNS = 6
# 块范围的回答本身要写四项、几十个字，比这更短的字段换写法省不了时间。
MIN_LENGTH = 200

_JOBS_SCANNED = 100
_REVISIONS_SCANNED = 20
_MAX_DOCUMENTS = 8
_RUNS_PER_DOCUMENT = 3

# 一次结果里的一个值：(字数, 是不是原文里连续的一段)
Use = Tuple[int, bool]


def judge(uses: Mapping[str, List[Use]]) -> Tuple[str, str]:
    """{文档内容: 各次结果} → (confirmed / rejected / insufficient, 原因)。"""
    total = len(uses)
    broken = sum(not all(copied for _, copied in runs) for runs in uses.values())
    if broken:
        return "rejected", f"{total} 份文档里有 {broken} 份的结果不是原文连续的一段"
    count = sum(len(runs) for runs in uses.values())
    if total < MIN_DOCUMENTS or count < MIN_RUNS:
        return "insufficient", (
            f"能用来核对的结果有 {total} 份不同文档、共 {count} 次，至少要 {MIN_DOCUMENTS} 份、共 {MIN_RUNS} 次"
        )
    length = round(median(length for runs in uses.values() for length, _ in runs))
    if length < MIN_LENGTH:
        return "rejected", f"每次都照抄原文，但通常只有 {length} 字，剪原文省不了时间"
    return "confirmed", f"{total} 份文档共 {count} 次结果都是原文连续的一段，通常 {length} 字"


async def check_proposals(
    result: Dict[str, Any], definition: Mapping[str, Any], configuration: Mapping[str, Any]
) -> Dict[str, Any]:
    """核对 propose_verbatim_fields 提名的字段；没通过的不再建议，原因换成核对结论。"""
    nominated = [row["key"] for row in result["fields"] if row["propose"]]
    if not nominated:
        return result
    properties = definition["data_schema"]["properties"]
    uses = await _collect_uses({key: properties[key] for key in nominated}, configuration)
    fields = []
    for row in result["fields"]:
        if row["propose"]:
            check, reason = judge(uses.get(row["key"], {}))
            row = {**row, "check": check, "propose": check == "confirmed", "reason": reason}
        fields.append(row)
    return {**result, "fields": fields}


async def _collect_uses(
    nodes: Mapping[str, Dict[str, Any]], configuration: Mapping[str, Any]
) -> Dict[str, Dict[str, List[Use]]]:
    """{字段: {文档内容: 各次结果}}，取最近的结果。"""
    tenant_id = str(configuration["tenant_id"])
    revisions = {
        str(row["id"]): (row.get("definition") or {}).get("data_schema") or {}
        for row in (await configuration_service.list_revisions(str(configuration["id"])))[:_REVISIONS_SCANNED]
    }
    jobs = []
    for job in await _completed_jobs(tenant_id, str(configuration["id"]), list(revisions)):
        schema = job.get("data_schema") or revisions.get(str(job.get("configuration_revision_id"))) or {}
        job["keys"] = _comparable_keys(nodes, schema, job.get("matched") or {})
        if job["keys"] and job.get("document_ids"):
            jobs.append(job)
    chosen = _choose(jobs, await _contents(tenant_id, [str(job["document_ids"][0]) for job in jobs]))
    data = await _result_data(tenant_id, [str(job["job_id"]) for job in chosen])

    by_parse: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for job in chosen:
        by_parse[str(job["parse_result_id"])].append(job)
    uses: Dict[str, Dict[str, List[Use]]] = {key: defaultdict(list) for key in nodes}
    # 一次只留一份解析原文在内存里：长文档的解析结果有好几 MB。
    for parse_result_id, same_source in by_parse.items():
        row = await result_service.get_result(parse_result_id)
        if not row or row.get("sample_key") != PARSE_SAMPLE_KEY or str(row.get("tenant_id")) != tenant_id:
            continue
        for key, content, use in await run_sync(_compare, row.get("data") or {}, same_source, data):
            uses[key][content].append(use)
    return uses


def _compare(
    parse_data: Dict[str, Any], jobs: List[Dict[str, Any]], data: Mapping[str, Any]
) -> List[Tuple[str, str, Use]]:
    source = _range_source(parse_data)
    found = []
    for job in jobs:
        payload = data.get(str(job["job_id"]))
        for record in payload if isinstance(payload, list) else [payload]:  # per_page 是逐页的数组
            if not isinstance(record, dict):
                continue
            for key, result_key in job["keys"].items():
                value = record.get(result_key)
                if isinstance(value, str) and value.strip():
                    found.append((key, job["content"], (len(value), source.has_copy(value))))
    return found


def _comparable_keys(
    nodes: Mapping[str, Dict[str, Any]], schema: Mapping[str, Any], matched: Mapping[str, Any]
) -> Dict[str, str]:
    """{模板字段: 结果里的字段名}；调用方自带字段名的任务按冻结的匹配记录对回模板字段。"""
    keys = {}
    for result_key, then in (schema.get("properties") or {}).items():
        record = matched.get("/properties/" + _pointer(result_key))
        key = record.get("standard_key") if isinstance(record, dict) else result_key
        now = nodes.get(key)
        if now is None or then.get(VERBATIM_MARKER) is True:
            continue
        if (then.get("description") or "") == (now.get("description") or ""):
            keys[key] = result_key
    return keys


def _choose(jobs: List[Dict[str, Any]], contents: Mapping[str, str]) -> List[Dict[str, Any]]:
    """新→旧，最多 _MAX_DOCUMENTS 份不同内容，每份最多 _RUNS_PER_DOCUMENT 次。"""
    taken: Dict[str, int] = {}
    chosen = []
    for job in jobs:
        document_id = str(job["document_ids"][0])
        content = contents.get(document_id) or document_id
        full = len(taken) >= _MAX_DOCUMENTS if content not in taken else taken[content] >= _RUNS_PER_DOCUMENT
        if full:
            continue
        taken[content] = taken.get(content, 0) + 1
        chosen.append({**job, "content": content})
    return chosen


async def _completed_jobs(tenant_id: str, configuration_id: str, revision_ids: List[str]) -> List[Dict[str, Any]]:
    """该模板最近完成的任务（新→旧）：按发布版本跑的，和调用方自带字段、只记了模板的。"""
    scope = [f"configuration_id.eq.{configuration_id}"]
    if revision_ids:
        scope.append(f"configuration_revision_id.in.({','.join(revision_ids)})")
    query = (
        supabase_service.client.table("processing_jobs")
        .select(
            "job_id,document_ids,configuration_revision_id,parse_result_id,"
            "data_schema:execution_spec->effective_params->data_schema,"
            "matched:execution_spec->field_matching->fields"
        )
        .eq("tenant_id", tenant_id)
        .eq("status", "completed")
        .not_.is_("parse_result_id", "null")
        .or_(",".join(scope))
        .order("created_at", desc=True)
        .limit(_JOBS_SCANNED)
    )
    return (await run_sync(query.execute)).data or []


async def _contents(tenant_id: str, document_ids: List[str]) -> Dict[str, str]:
    """{文档 id: 内容哈希}；没有哈希的（多文件拼装、历史文档）由调用处按文档 id 算。"""
    if not document_ids:
        return {}
    query = (
        supabase_service.client.table("documents").select("id,content_hash")
        .eq("tenant_id", tenant_id)
        .in_("id", sorted(set(document_ids)))
    )
    return {str(row["id"]): row["content_hash"] for row in (await run_sync(query.execute)).data or []
            if row.get("content_hash")}
