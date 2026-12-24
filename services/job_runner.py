"""唯一 Job 执行 Seam：按 Configuration Type 分发 handler。

调用方（worker / API）只需调用 JobRunner.run(job)：
1. 若 job 固定了 configuration_revision_id，加载 Revision 与其 Configuration；
2. 按 Configuration.type 选择 handler；
3. 两者都无：fail-closed 拒绝。

新增能力只需注册一个 handler，不需要改路由或 worker。
"""

import asyncio
from typing import Any, Awaitable, Callable, Dict, Optional

from loguru import logger

from services.configuration_service import configuration_service

JobHandler = Callable[..., Awaitable[Any]]

EXTRACT_CONFIGURATION_TYPE = "extract"
PARSE_CONFIGURATION_TYPE = "parse"
CLASSIFY_CONFIGURATION_TYPE = "classify"
SPLIT_CONFIGURATION_TYPE = "split"
REVIEW_CONFIGURATION_TYPE = "review"
MAX_REVIEW_DOCUMENTS = 10
# 比对没有模板，只是执行能力名。
COMPARE_CAPABILITY = "compare"

# 领取次数上限：attempts 每次（重）认领加一，超过上限说明前几次执行都没走到终态。重启打断一次很常见，
# 长任务偶尔赶上两次发版；连续三次没跑完就按“这个任务让进程崩溃”处理，否则它按创建时间总排在
# 队首，反复拖垮同进程的其他任务。Extract 另有上限 EXTRACT_MAX_ATTEMPTS。
MAX_CLAIM_ATTEMPTS = 3


def _default_handlers() -> Dict[str, JobHandler]:
    from services.parse_service import handle_parse_job

    return {
        EXTRACT_CONFIGURATION_TYPE: handle_extract_job,
        PARSE_CONFIGURATION_TYPE: handle_parse_job,
        CLASSIFY_CONFIGURATION_TYPE: handle_classify_job,
        SPLIT_CONFIGURATION_TYPE: handle_split_job,
        REVIEW_CONFIGURATION_TYPE: handle_review_job,
        COMPARE_CAPABILITY: handle_compare_job,
    }


class JobRunnerError(Exception):
    pass


async def handle_extract_job(
    job: Dict[str, Any],
    revision: Optional[Dict[str, Any]] = None,
    configuration: Optional[Dict[str, Any]] = None,
) -> Any:
    """extract handler：委托给 services.extract_service（#32 v3.1 / ADR-0009）。"""
    from services.extract_service import handle_extract_job as _handle_extract_job

    return await _handle_extract_job(job, revision, configuration)


async def _handle_parse_result_capability(
    *,
    kind: str,
    job: Dict[str, Any],
) -> Any:
    """Classify / Split / Review / Compare handler（ADR-0047）：取得完整解析 → 调模型或比对 → 经认领感知 RPC 原子交卷。"""
    from services import jobs as job_store
    from services.jobs import JobExecution
    from services.result_service import result_service

    # store 绑定 services.jobs：测试 patch services.jobs.* 继续生效（与 parse/extract 一致）。
    execution = JobExecution.from_job(job, capability=kind, store=job_store)
    if execution is None:
        logger.error(f"{kind} Job 缺少认领信息，跳过执行且不写终态: job_id={job.get('job_id')}")
        return None

    tenant_id = job.get("tenant_id")
    document_ids = job.get("document_ids") or []
    if not tenant_id or not document_ids:
        await execution.commit_failure("任务缺少 tenant_id 或 document_ids")
        return None

    if kind == REVIEW_CONFIGURATION_TYPE:
        if len(document_ids) > MAX_REVIEW_DOCUMENTS:
            await execution.commit_failure(f"Review Job 最多包含 {MAX_REVIEW_DOCUMENTS} 份文档")
            return None
    elif kind == COMPARE_CAPABILITY:
        if len(document_ids) != 2:
            await execution.commit_failure("Compare Job 必须正好包含两份文档")
            return None
    elif len(document_ids) != 1:
        await execution.commit_failure("Classify/Split Job 必须且只能包含一个文档")
        return None

    # 心跳贯穿绑定、解析、模型调用与交卷；失锁后 JobExecution.lost 置位，下面的每一步据此停手。
    stop_event = asyncio.Event()
    heartbeat = asyncio.create_task(
        execution.heartbeat(stop_event, interval=_capability_heartbeat_interval())
    )
    try:
        return await _run_parse_result_capability(
            execution=execution,
            job_store=job_store,
            results=result_service,
            kind=kind,
            job=job,
        )
    finally:
        stop_event.set()
        await asyncio.gather(heartbeat, return_exceptions=True)


def _capability_heartbeat_interval() -> float:
    from config.settings import settings

    return max(30.0, float(settings.DOC_WORKER_STALE_LOCK_SECONDS) / 3.0)


async def _await_unless_lost(awaitable: Awaitable[Any], *, lost: asyncio.Event) -> Any:
    """等待解析与模型调用；认领一失效就取消并返回 None。

    返回 None 只表示“认领已失效、执行已取消”：调用方既不交卷也不写终态。
    """
    call = asyncio.ensure_future(awaitable)
    lost_waiter = asyncio.create_task(lost.wait())
    try:
        await asyncio.wait({call, lost_waiter}, return_when=asyncio.FIRST_COMPLETED)
        return None if lost.is_set() else call.result()
    finally:
        for task in (call, lost_waiter):
            if not task.done():
                task.cancel()
        await asyncio.gather(call, lost_waiter, return_exceptions=True)


async def _stored_capability_result(results: Any, job_id: str, tenant_id: Any) -> Any:
    """本 Job 已交卷的 Classify/Split/Review/Compare Result（sample_key=default）的 data；没有则 None。"""
    rows = await results.list_results(
        job_id=job_id, tenant_id=tenant_id, sample_key="default", limit=1
    )
    return rows[0].get("data") if rows else None


async def _confirmed_capability_result(
    job_store: Any, results: Any, job_id: str, tenant_id: Any
) -> Any:
    """交卷响应不确定时的回读：Job 已完成且产物在，才算已交卷。"""
    job = await job_store.get_job(job_id)
    if not job or job.get("status") != "completed":
        return None
    return await _stored_capability_result(results, job_id, tenant_id)


def _frozen_inputs(job: Dict[str, Any]) -> tuple[Dict[str, Any], Dict[str, Any]]:
    """(规则, 解析参数)：只读受理时冻结的执行规格（ADR-0047 决定 2）。"""
    spec = job.get("execution_spec") or {}
    if spec.get("spec_version") != "1":
        raise JobRunnerError(f"不支持的执行规格版本: {spec.get('spec_version')}")
    params = spec["effective_params"]
    return params["rules"], dict(params["parse_params"])


def _pdf_pages(file_path: str) -> int:
    from services.pdfium_pdf import pdfium_document

    with pdfium_document(file_path) as document:
        return len(document)


async def _parse_document(document_id: str, rules: Dict[str, Any], parse_params: Dict[str, Any]) -> Any:
    """在本任务里解析文档。分类带 max_pages 时 PDF 只解析前 N 页，否则解析全文。"""
    from services.base import run_sync
    from services.mineru_task_adapter import adopt_retired_backend
    from services.parse_request_service import compact_target_pages
    from services.parse_service import annotate_parse_provenance, apply_parse_postprocess
    from services.parser_adapter import get_parser_adapter, parse_with_retry
    from services.supabase_service import supabase_service

    document = await supabase_service.get_document(document_id)
    if not document or not document.get("file_path"):
        raise JobRunnerError(f"文档不存在或缺少文件: {document_id}")
    file_path = document["file_path"]

    params = adopt_retired_backend(parse_params)
    max_pages = rules.get("max_pages")
    total = None
    if max_pages and file_path.lower().endswith(".pdf"):
        total = await run_sync(lambda: _pdf_pages(file_path))
        # 页数不超过 N 时不带页范围：得到的是完整解析，以后可以复用。
        if total > max_pages:
            params["page_ranges"] = compact_target_pages(list(range(1, max_pages + 1)))

    parsed = await parse_with_retry(get_parser_adapter(params), file_path, params)
    apply_parse_postprocess(parsed, params)
    annotate_parse_provenance(parsed, file_path, params)
    if params.get("page_ranges") and parsed.engine["coverage"].get("expected_page_count") is None:
        parsed.engine["coverage"]["expected_page_count"] = total
    return parsed


async def _commit_parse(commit: Callable[..., Awaitable[Any]], claim: Any, scope: tuple, parsed: Any) -> Dict[str, Any]:
    args = (claim.job_id, claim.worker_id, claim.attempts, *scope, parsed.to_dict(), parsed.engine)
    try:
        return await commit(*args)
    except Exception as exc:
        # 同一认领重发是幂等的（already_bound），响应丢失时直接重发一次。
        logger.opt(exception=exc).warning(f"解析结果提交响应不确定，重发: job_id={claim.job_id}")
        return await commit(*args)


async def _bound_parse(
    *,
    execution: Any,
    kind: str,
    bind: Callable[..., Awaitable[Any]],
    commit: Callable[..., Awaitable[Any]],
    scope: tuple,
    document_id: str,
    rules: Dict[str, Any],
    parse_params: Dict[str, Any],
    document_name: Optional[str] = None,
) -> Optional[tuple[str, Dict[str, Any], str]]:
    """一份文档的输入：(ParseResult id, data, reused|parsed)；认领已失效返回 None。

    scope 是绑定与写入函数在认领三元组之后多收的参数（审核、比对按文档绑定，传 document_id）。
    """
    claim = execution.claim

    # 输入绑定（迁移 063/064/066）：数据库按 tenant + document 固定一份完整的 ParseResult 并带回其 data，
    # 重试只读该绑定。文档没有完整解析时在本任务里解析，写入即绑定到本任务。
    binding = await bind(claim.job_id, claim.worker_id, claim.attempts, *scope)
    status = binding.get("status")
    if status == "invalid":
        raise JobRunnerError(f"ParseResult 绑定被拒绝: {binding.get('reason')}")
    if status not in ("bound", "unavailable"):
        # stale / stale_token / not_found：认领已失效或 Job 不在处理中，数据库既没给输入也不会收写入。
        logger.warning(
            f"{kind} Job 输入绑定未生效，停手: job_id={execution.job_id} "
            f"status={status} reason={binding.get('reason')}"
        )
        return None
    if status == "bound":
        source = "parsed" if binding.get("reason") == "own_parse" else "reused"
        return binding.get("result_id"), binding.get("parse_data") or {}, source

    if not await execution.update_stage("parsing"):
        return None
    try:
        parsed = await _parse_document(document_id, rules, parse_params)
    except Exception as exc:
        if document_name is None:
            raise
        # 多份文档时要说清是哪一份；解析服务的内部信息只进日志。
        logger.opt(exception=exc).warning(f"{kind} Job 解析失败: job_id={execution.job_id} {document_id}")
        raise JobRunnerError(f"文档「{document_name}」解析失败，请检查文件后重新提交") from exc
    committed = await _commit_parse(commit, claim, scope, parsed)
    if committed.get("status") in ("stale_token", "not_found"):
        return None
    if committed.get("status") not in ("bound", "already_bound"):
        raise JobRunnerError(f"解析结果提交被拒绝: {committed.get('reason')}")
    return committed.get("result_id"), parsed.to_dict(), "parsed"


def _model_invoke(job_id: str, usage: Dict[str, int]) -> Callable[..., Awaitable[Any]]:
    """分类 / 拆分 / 审核的模型调用接缝；用量在这里累计，任务失败时已发生的调用也记得上。"""
    from config.settings import settings
    from services import llm_invoke

    async def invoke(messages: Any, logical_call_id: str) -> Any:
        thinking, reasoning_effort = llm_invoke.resolve_thinking("disabled")
        # 传输重试沿用 invoke_llm_with_retry 的策略。
        call = llm_invoke.invoke_llm_with_retry.retry.wraps(llm_invoke.invoke_llm)
        response = await call(
            messages,
            json_mode=True,
            temperature=0,
            thinking=thinking,
            reasoning_effort=reasoning_effort,
            max_output_tokens=settings.LLM_MAX_OUTPUT_TOKENS,
            timeout=float(settings.EXTRACT_TIMEOUT_SECONDS),
            logical_call_id=f"{job_id}:{logical_call_id}",
        )
        usage["model_requests"] += 1
        usage["input_tokens"] += response.input_tokens or 0
        usage["output_tokens"] += response.output_tokens or 0
        return response

    return invoke


async def _sort_document(
    *,
    execution: Any,
    job_store: Any,
    kind: str,
    job: Dict[str, Any],
    usage: Dict[str, int],
) -> Optional[tuple[Any, Dict[str, Any], str]]:
    """(结果, engine, 消费的 ParseResult id)；认领已失效返回 None。"""
    from services import document_sorting

    rules, parse_params = _frozen_inputs(job)
    bound = await _bound_parse(
        execution=execution, kind=kind,
        bind=job_store.bind_capability_parse_result,
        commit=job_store.commit_capability_parse_result,
        scope=(), document_id=str(job["document_ids"][0]), rules=rules, parse_params=parse_params,
    )
    if bound is None:
        return None
    parse_result_id, parse_data, parse_source = bound

    if not await execution.update_stage("llm"):
        return None
    run = (document_sorting.classify_document if kind == CLASSIFY_CONFIGURATION_TYPE
           else document_sorting.split_document)
    outcome = await run(parse_data=parse_data, rules=rules, invoke=_model_invoke(execution.job_id, usage))

    result = outcome.result
    if kind == CLASSIFY_CONFIGURATION_TYPE:
        # 只解析了前 N 页时，页数仍报整份文件的页数。
        total = ((parse_data.get("engine") or {}).get("coverage") or {}).get("expected_page_count")
        if isinstance(total, int) and total > result["page_count"]:
            result = {**result, "page_count": total}
    engine = {
        "capability": kind,
        "parse_source": parse_source,
        "usage": outcome.usage,
        "trace": outcome.trace,
    }
    return result, engine, parse_result_id


def _document_name(document: Dict[str, Any]) -> str:
    return str(document.get("display_name") or document.get("original_file_name")
               or document.get("file_name") or document.get("id"))


async def _bound_documents(
    *,
    execution: Any,
    job_store: Any,
    kind: str,
    job: Dict[str, Any],
) -> Optional[tuple[list, Dict[str, str], str]]:
    """审核与比对的输入：(按任务顺序的文档, 各自的 reused|parsed, 第一份的 ParseResult id)；认领已失效返回 None。

    逐份取得解析（解析服务是共用的一块 GPU，不并发）。
    """
    from services.document_review import ReviewDocument
    from services.supabase_service import supabase_service

    rules, parse_params = _frozen_inputs(job)
    labels = {str(item["document_id"]): item.get("label") for item in job["execution_spec"]["documents"]}
    documents: list = []
    sources: Dict[str, str] = {}
    result_ids: list = []
    for document_id in (str(item) for item in job["document_ids"]):
        row = await supabase_service.get_document(document_id)
        if not row:
            raise JobRunnerError(f"文档不存在: {document_id}")
        name = _document_name(row)
        bound = await _bound_parse(
            execution=execution, kind=kind,
            bind=job_store.bind_review_parse_result,
            commit=job_store.commit_review_parse_result,
            scope=(document_id,), document_id=document_id, rules=rules, parse_params=parse_params,
            document_name=name,
        )
        if bound is None:
            return None
        result_id, parse_data, sources[document_id] = bound
        result_ids.append(result_id)
        documents.append(ReviewDocument(
            document_id=document_id, name=name, label=labels.get(document_id), parse_data=parse_data,
            file_path=str(row.get("file_path") or "")))
    # 交卷函数核对的是第一份文档的绑定，其余文档的绑定由 commit_review_job 自己核对。
    return documents, sources, result_ids[0]


async def _review_documents(
    *,
    execution: Any,
    job_store: Any,
    kind: str,
    job: Dict[str, Any],
    usage: Dict[str, int],
) -> Optional[tuple[Any, Dict[str, Any], str]]:
    """审核版的 _sort_document：取得每份文档的解析，再一起审核。"""
    from services import document_review

    bound = await _bound_documents(execution=execution, job_store=job_store, kind=kind, job=job)
    if bound is None:
        return None
    documents, sources, parse_result_id = bound

    if not await execution.update_stage("llm"):
        return None
    rules, _ = _frozen_inputs(job)
    outcome = await document_review.review_documents(
        documents=documents, rules=rules, invoke=_model_invoke(execution.job_id, usage))
    engine = {
        "capability": kind,
        "parse_sources": sources,
        "usage": outcome.usage,
        "trace": outcome.trace,
    }
    return outcome.result, engine, parse_result_id


async def _compare_documents(
    *,
    execution: Any,
    job_store: Any,
    kind: str,
    job: Dict[str, Any],
    usage: Dict[str, int],
) -> Optional[tuple[Any, Dict[str, Any], str]]:
    """比对版的 _sort_document：全部由程序算，不调用模型，usage 保持为零。"""
    from services.base import run_sync
    from services.document_compare import compare_documents

    bound = await _bound_documents(execution=execution, job_store=job_store, kind=kind, job=job)
    if bound is None:
        return None
    (before, after), sources, parse_result_id = bound

    # 沿用模型能力的 llm 阶段表示“正在算结果”：数据库和页面都认识它，页面按能力显示文字。
    if not await execution.update_stage("llm"):
        return None
    # 长文件要算一阵，放到线程里，别挡住心跳。
    result = await run_sync(compare_documents, before=before, after=after)
    engine = {"capability": kind, "parse_sources": sources, "usage": usage, "trace": {}}
    return result, engine, parse_result_id


async def _run_parse_result_capability(
    *,
    execution: Any,
    job_store: Any,
    results: Any,
    kind: str,
    job: Dict[str, Any],
) -> Any:
    """认领仍有效时的一次 Classify/Split/Review/Compare 执行。

    - 失败只经 JobExecution.commit_failure 写入：它携带认领身份，失效的执行者连失败也写不进去；
    - 成功交卷走 JobExecution.commit_success：响应不确定时回读确认或重发同一次交卷，不盲标失败。
    """
    from services.jobs import ControlFailure

    if kind == REVIEW_CONFIGURATION_TYPE:
        from services.document_review import ReviewError as CapabilityError

        produce = _review_documents
    elif kind == COMPARE_CAPABILITY:
        from services.document_compare import CompareError as CapabilityError

        produce = _compare_documents
    else:
        from services.document_sorting import SortingError as CapabilityError

        produce = _sort_document

    tenant_id = job.get("tenant_id")
    usage = {"input_tokens": 0, "output_tokens": 0, "model_requests": 0}
    failed_engine = {"capability": kind, "usage": usage}

    try:
        produced = await _await_unless_lost(
            produce(
                execution=execution, job_store=job_store, kind=kind,
                job=job, usage=usage,
            ),
            lost=execution.lost,
        )
    except ControlFailure:
        produced = None
    except (CapabilityError, JobRunnerError) as exc:
        logger.warning(f"{kind} Job 失败: job_id={execution.job_id} {exc}")
        await execution.commit_failure(str(exc), engine=failed_engine)
        return None
    except Exception as exc:
        logger.exception(f"{kind} Job 执行失败: job_id={execution.job_id}")
        await execution.commit_failure(str(exc), engine=failed_engine)
        return None
    if produced is None:
        # 失锁停止：解析与模型调用已取消；Job 可能正由另一个 attempt 执行，不交卷也不写终态。
        logger.warning(f"{kind} Job 认领已失效，停止执行且不写终态: job_id={execution.job_id}")
        return None
    result, engine, parse_result_id = produced

    try:
        execution.ensure_window("commit")
    except ControlFailure:
        logger.warning(f"{kind} Job 交卷前认领已失效，不写终态: job_id={execution.job_id}")
        return None

    try:
        return await execution.commit_success(
            result,
            confirm=lambda: _confirmed_capability_result(
                job_store, results, execution.job_id, tenant_id
            ),
            existing=lambda: _stored_capability_result(results, execution.job_id, tenant_id),
            result_data=result,
            engine=engine,
            parse_result_id=parse_result_id,
        )
    except ControlFailure as exc:
        # 数据库明确答复什么都没写（expired / commit_rejected）：这才经认领感知交卷标失败。
        await execution.commit_failure(f"{exc.reason}: {exc.message}".strip(": "), engine=failed_engine)
        return None
    except Exception as exc:
        # 交卷路径上的其他异常：写没写进去不确定，不标失败。Job 留在 processing，失锁重领后的
        # 新 attempt 会重发交卷或读到 already_committed。
        logger.opt(exception=exc).error(
            f"{kind} Job 成功交卷状态不确定，不标失败: job_id={execution.job_id}"
        )
        return None


async def handle_classify_job(
    job: Dict[str, Any],
    revision: Optional[Dict[str, Any]] = None,
    configuration: Optional[Dict[str, Any]] = None,
) -> Any:
    return await _handle_parse_result_capability(kind=CLASSIFY_CONFIGURATION_TYPE, job=job)


async def handle_split_job(
    job: Dict[str, Any],
    revision: Optional[Dict[str, Any]] = None,
    configuration: Optional[Dict[str, Any]] = None,
) -> Any:
    return await _handle_parse_result_capability(kind=SPLIT_CONFIGURATION_TYPE, job=job)


async def handle_review_job(
    job: Dict[str, Any],
    revision: Optional[Dict[str, Any]] = None,
    configuration: Optional[Dict[str, Any]] = None,
) -> Any:
    return await _handle_parse_result_capability(kind=REVIEW_CONFIGURATION_TYPE, job=job)


async def handle_compare_job(
    job: Dict[str, Any],
    revision: Optional[Dict[str, Any]] = None,
    configuration: Optional[Dict[str, Any]] = None,
) -> Any:
    return await _handle_parse_result_capability(kind=COMPARE_CAPABILITY, job=job)


async def _fail_if_attempts_exhausted(execution_type: str, job: Dict[str, Any]) -> bool:
    """领取次数超限的 Job 经认领感知交卷记 failed；返回 True 表示不得再执行。"""
    from config.settings import settings
    from services import jobs as job_store
    from services.jobs import Claim, JobExecution

    claim = Claim.from_job(job)
    is_extract = execution_type == EXTRACT_CONFIGURATION_TYPE
    limit = settings.EXTRACT_MAX_ATTEMPTS if is_extract else MAX_CLAIM_ATTEMPTS
    if claim is None or claim.attempts <= limit:
        return False

    error = f"attempts_exceeded: attempts={claim.attempts}"
    payload: Dict[str, Any] = {}
    if is_extract:
        from services.extract_service import _usage_summary

        payload["engine"] = {"usage": _usage_summary([])}
    else:
        error += "（任务多次执行中断，已停止重试；请检查文件后重新提交）"
    logger.error(f"领取次数超限，不再执行: job_id={claim.job_id} {error}")
    execution = JobExecution(claim, capability=execution_type, store=job_store)
    await execution.commit_failure(error, **payload)
    return True


class JobRunner:

    def __init__(self, handlers: Optional[Dict[str, JobHandler]] = None):
        if handlers is None:
            handlers = _default_handlers()
        self._handlers: Dict[str, JobHandler] = dict(handlers)

    @property
    def handlers(self) -> Dict[str, JobHandler]:
        return dict(self._handlers)

    async def _resolve_dispatch(
        self,
        job: Dict[str, Any],
    ) -> tuple[str, Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        """判别执行定义（fail-closed）：

        1. execution_spec：参数化能力（ADR-0007），无 Configuration Revision
        2. configuration_revision_id：按 Revision 所属 Configuration.type
        3. 两者都无：拒绝——来源不明的历史 Job 不得回落旧抽取路径
        """
        spec = job.get("execution_spec")
        profile_only = isinstance(spec, dict) and spec.get("kind") == "revision_parse_profile"
        if profile_only:
            if (spec.get("capability") != "extract" or spec.get("spec_version") != "1" or
                    str(spec.get("revision_id")) != str(job.get("configuration_revision_id"))):
                raise JobRunnerError("Invalid revision parse profile binding")
        if isinstance(spec, dict) and spec and not profile_only:
            capability = spec.get("capability")
            if not capability:
                raise JobRunnerError("execution_spec 缺少 capability")
            return str(capability), None, None

        revision_id = job.get("configuration_revision_id")
        if not revision_id:
            raise JobRunnerError(
                "Job 缺少执行定义（execution_spec 与 configuration_revision_id 均缺失）"
            )

        revision = await configuration_service.get_revision(str(revision_id))
        if not revision:
            raise JobRunnerError(f"Configuration Revision 不存在: {revision_id}")

        configuration = await configuration_service.get_configuration(
            revision["configuration_id"]
        )
        if not configuration:
            raise JobRunnerError(
                f"Configuration 不存在: {revision['configuration_id']}"
            )

        if profile_only and configuration.get("type") != "extract":
            raise JobRunnerError("Revision parse profile is only valid for Extract")
        return configuration.get("type"), revision, configuration

    async def run(self, job: Dict[str, Any]) -> Any:
        """判别执行定义并分发到对应 handler。

        Relay 模式（平台部署）下：
        - 绑定 Job 行上的 platform_invocation_id，供模型客户端归因；
        - 缺少 Invocation 的模型类 Job 直接失败（模型归因不可缺）；
        - classify/split/review 属 P1 能力（未接入 Relay 前明确失败，不静默直连）。
        """
        execution_type, revision, configuration = await self._resolve_dispatch(job)

        handler = self._handlers.get(execution_type)
        if handler is None:
            raise JobRunnerError(f"未注册的执行能力: {execution_type}")

        from services import platform_model_client

        relay_mode = platform_model_client.model_access_mode() == "relay"
        model_kinds = {
            EXTRACT_CONFIGURATION_TYPE,
            PARSE_CONFIGURATION_TYPE,
            CLASSIFY_CONFIGURATION_TYPE,
            SPLIT_CONFIGURATION_TYPE,
            REVIEW_CONFIGURATION_TYPE,
        }
        if relay_mode and execution_type in {
            CLASSIFY_CONFIGURATION_TYPE, SPLIT_CONFIGURATION_TYPE, REVIEW_CONFIGURATION_TYPE,
        }:
            raise JobRunnerError(
                f"MODEL_CAPABILITY_UNAVAILABLE: {execution_type} 尚未接入平台 Relay"
            )

        invocation_id = str(job.get("platform_invocation_id") or "").strip()
        if relay_mode and not invocation_id and execution_type in model_kinds:
            raise JobRunnerError(
                "MODEL_INVOCATION_MISSING: 平台模式下模型 Job 缺少 Invocation 引用"
            )

        if await _fail_if_attempts_exhausted(execution_type, job):
            return None

        logger.info(
            f"JobRunner 分发: job_id={job.get('job_id')} "
            f"capability={execution_type} "
            f"revision={job.get('configuration_revision_id') or 'none'} "
            f"platform_invocation={'yes' if invocation_id else 'no'}"
        )
        token = platform_model_client.bind_platform_invocation(
            invocation_id if invocation_id else None
        )
        try:
            return await handler(job=job, revision=revision, configuration=configuration)
        finally:
            platform_model_client.restore_platform_invocation(token)


job_runner = JobRunner()
