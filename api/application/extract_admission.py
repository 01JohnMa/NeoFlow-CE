"""抽取受理的应用服务：一次 Extract 提交从执行定义到事务受理走完的地方。

公共 v1 的 ``/extract-jobs`` 直接到这里，不再经抽取路由转调。一次提交依次是：
定下执行定义（ADR-0015 的按次覆盖、ADR-0032 的按名称登记与继承）→ 上传前的在途预检 →
Document Ingestion（多文件在此拼装，ADR-0012）→ 事务受理 ``admit_extract_request``（迁移 060）
→ 受理未成立时清理文档。

幂等键的预留、绑定与撤销都由本模块持有：

* 带键的提交先为该键写下占位记录，前一个同键请求受理完成之前，后续同键提交拿到
  409 IDEMPOTENCY_KEY_IN_USE；
* 受理事务把占位记录与新 Job 在同一个事务里绑定（``p_idempotency_reserved``）。绑定之后本模块
  不再写这条记录：没有第二次写入，也就没有"Job 已建、绑定已成，入口又去 complete / release"的窗口；
* 只有提交没有走完时才撤销占位。撤销只删尚未绑定的记录，所以受理调用的响应丢失、事务其实
  已经提交时，键仍指向那个 Job，重放拿得回它；那份文档也归这个 Job，清理动不了它。

上传内容只读一遍：一次遍历同时得到请求指纹用的摘要和单文件的内容哈希（在途预检用）；
调用方已经算好的摘要直接传入，不再重算。

错误沿用既有的 HTTPException 族：公共 v1 由异常处理器翻成 problem，内部入口保持原样。
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence

from fastapi import HTTPException, UploadFile
from loguru import logger

from api.dependencies.auth import CurrentUser
from api.exceptions import AuthorizationError, CodedHTTPException
from services.approved_field_matching import resolve_approved
from services.automatic_configuration import (
    load_approved_catalog,
    load_registered_contract,
    record_template_field_library,
    register_caller_configuration,
    register_named_configuration,
)
from services.caller_contract import normalize_fields
from services.caller_field_set import CallerFieldSetError, compile_caller_field_set
from services.configuration_service import configuration_service
from services.document_ingestion import ingest_document_files
from services.evidence import catalog_derived_paths, catalog_key_columns
from services.extract_service import (
    ExtractFailure,
    build_execution_spec,
    catalog_error,
    published_parse_profile_spec,
    resolve_extract_spec,
)
from services.extraction.profile import StrategyProfileError, resolve_strategy_profile
from services.idempotency_service import idempotency_service
from services.json_schema_fields import fields_from_json_schema, looks_like_json_schema
from services.remote_file import fetch_remote_upload
from services.supabase_service import supabase_service
from services.template_field_matching import library_rows

# 与 admit_extract_request（迁移 060）里的 c_operation、057 的 claim / release 同名
IDEMPOTENCY_OPERATION = "extract-jobs"
# ADR-0043：catalog 表单字段的原始串（序列化形态）上限。
CATALOG_MAX_BYTES = 4 * 1024 * 1024


@dataclass(frozen=True)
class UploadDigest:
    """一次读上传得到的摘要，由 digest_uploads 产出。

    combined：按提交顺序对每个文件的（长度, 内容）连续求的 SHA-256，是请求指纹里"上传内容"的部分。
    single_content_hash：恰好一个文件时它的内容 SHA-256，与 Document Ingestion 写进 documents 的
    content_hash 同值，上传前的在途预检按它查；多文件提交为 None，预检豁免（ADR-0013）。
    """

    combined: str
    single_content_hash: Optional[str] = None


@dataclass(frozen=True)
class ExtractSubmission:
    """调用方的一次 Extract 提交：表单原始取值，未经 strip 或规范化。

    uploads 与 file_url 二选一：前者是已经到齐的上传（含按链接取回的文件），后者由本服务取回。
    digest 是调用方对同一批 uploads 已经算好的摘要；给了就不再读上传。idempotency_key 为空表示不带键。
    catalog 是可选的调用方目录（JSON 数组字符串，ADR-0043），只配 Agentic 模版使用。
    """

    user: CurrentUser
    uploads: Sequence[UploadFile] = ()
    file_url: Optional[str] = None
    template_code: Optional[str] = None
    fields: Optional[str] = None
    data_schema: Optional[str] = None
    cite_sources: bool = True
    idempotency_key: Optional[str] = None
    digest: Optional[UploadDigest] = None
    catalog: Optional[str] = None


@dataclass(frozen=True)
class ExtractAdmission:
    """受理结果。replayed 为真表示拿回的是同键的原任务，document_id 是原来那一份文档。"""

    job_id: str
    document_id: str = ""
    template_code: str = ""
    revision_id: Optional[str] = None
    replayed: bool = False


@dataclass(frozen=True)
class _Execution:
    """受理之前定下的执行定义与归属。

    spec 不为空：按次覆盖或自动登记的提交，执行规格已在上传之前定稿并校验过。
    spec 为空：只传模板编码的提交，带的是已发布的 Revision，执行规格在文档入库之后才定稿
    （沿用原有次序：定稿失败时同样清理已上传的文档）。
    """

    configuration_id: str
    template_code: str
    revision: Optional[Dict[str, Any]] = None
    spec: Optional[Dict[str, Any]] = None
    library: List[Dict[str, Any]] = field(default_factory=list)
    catalog: Optional[List[Dict[str, Any]]] = None


async def digest_uploads(uploads: Sequence[UploadFile]) -> UploadDigest:
    """只读一遍上传，同时得到请求指纹用的摘要和单文件的内容哈希；读完回到文件头。"""
    combined = hashlib.sha256()
    single: Optional[str] = None
    for index, item in enumerate(uploads):
        data = await item.read()
        await item.seek(0)
        combined.update(len(data).to_bytes(8, "big"))
        combined.update(data)
        if index == 0 and len(uploads) == 1:
            single = hashlib.sha256(data).hexdigest()
    return UploadDigest(combined=combined.hexdigest(), single_content_hash=single)


def request_fingerprint(
    digest: str,
    *,
    template_code: Optional[str],
    fields: Optional[str],
    data_schema: Optional[str],
    cite_sources: bool,
    catalog: Optional[str] = None,
) -> str:
    """一次提交的请求指纹：上传内容摘要加表单原始取值（未经 strip、未经规范化）。

    预留幂等键和受理核对这个键用的是同一个式子，只在这里定义一次。
    catalog 计入指纹（ADR-0043）：同一个键配不同的目录是不同请求。
    """
    source = f"{digest}|{template_code or ''}|{fields or ''}|{data_schema or ''}"
    if cite_sources is False:
        source += "|cite_sources=false"
    if catalog is not None and catalog.strip():
        source += f"|catalog={catalog}"
    return hashlib.sha256(source.encode()).hexdigest()


def idempotency_owner(user: CurrentUser) -> str:
    """幂等键的归属：平台调用是 caller_id，用户调用是"租户:用户"。"""
    if user.platform_context:
        return user.platform_context.caller_id
    return f"{user.tenant_id}:{user.user_id}"


def root_instruction_of(definition: Dict[str, Any]) -> str:
    """整体抽取说明（ADR-0015）：只认 root_instruction，不留旧格式回退。

    ADR-0015 之前发布的 Revision 没有 root_instruction 键——按无兼容口径
    直接 422，补填重发布后即可用；不做读取期回退。
    """
    return str(definition.get("root_instruction") or "").strip()


def parse_catalog(raw: Optional[str]) -> Optional[List[Dict[str, Any]]]:
    """catalog 表单字段 → 目录记录列表（ADR-0043）；不合格抛 422，空值视为未提供。

    规则：1–20000 项的 JSON 数组，每项是对象，键是字符串，值是字符串或 null，
    序列化后不超过 4 MiB。形状与上限与执行快照还原的 catalog_error 共用同一套规则。
    """
    if raw is None or not raw.strip():
        return None
    if len(raw.encode("utf-8")) > CATALOG_MAX_BYTES:
        raise HTTPException(status_code=422, detail="catalog 序列化后不能超过 4 MiB")
    try:
        catalog = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=422, detail=f"catalog 必须是合法 JSON 数组: {exc.msg}") from exc
    error = catalog_error(catalog)
    if error is not None:
        raise HTTPException(status_code=422, detail=error)
    return [dict(record) for record in catalog]


_CATALOG_TIER_MESSAGE = (
    "目录（catalog）只能配 Agentic 模版使用：extraction_strategy 为 source_page_routed 或 "
    "agentic_source_page_routed、target 为 per_doc"
)


_CATALOG_FIELDS_MESSAGE = (
    "目录（catalog）只能配声明了目录字段（x-neoflow-catalog-key 或 x-neoflow-catalog-derived）的模版使用；"
    "该模版没有目录字段，去掉 catalog 再提交"
)


def reject_unusable_catalog(catalog: Optional[List[Dict[str, Any]]], definition: Dict[str, Any]) -> None:
    """目录只配用得上它的模版（ADR-0043）：执行配置是 Agentic、能跑第一遍工具循环，且 schema 声明了目录字段。

    受理阶段解析不到策略（按次声明、自动登记的执行配置都是 Normal）时按最保守的做法拒绝。
    没有目录字段的模版收了目录，只会多出用不上的 lookup 工具和目录规则，同样拒绝。
    """
    if catalog is None:
        return
    try:
        profile = resolve_strategy_profile({"effective_params": definition})
    except StrategyProfileError as exc:
        raise HTTPException(status_code=422, detail=_CATALOG_TIER_MESSAGE) from exc
    if not profile.first_pass_tools:
        raise HTTPException(status_code=422, detail=_CATALOG_TIER_MESSAGE)
    schema = definition.get("data_schema")
    schema = schema if isinstance(schema, dict) else {}
    if not (catalog_key_columns(schema) or catalog_derived_paths(schema)):
        raise HTTPException(status_code=422, detail=_CATALOG_FIELDS_MESSAGE)


async def submit_extract(
    submission: ExtractSubmission,
    *,
    request_guard: Optional[Callable[[], Awaitable[None]]] = None,
) -> ExtractAdmission:
    """受理一次 Extract 提交，返回 Job。

    带幂等键时先为它预留：同一个键已经绑定了任务就把它拿回来（replayed），内容对不上是
    422 IDEMPOTENCY_KEY_REUSED，前一个同键请求仍在受理是 409 IDEMPOTENCY_KEY_IN_USE。

    request_guard 是入口层的入参守卫（比如拒绝内部选择器），在预留之后、受理之前执行；
    它拒绝时本次预留一并撤销，错误优先级与既有的公共 v1 一致。
    """
    uploads, digest = await _submission_source(submission)
    idempotency = _idempotency_context(submission, digest)
    reserved = False
    if idempotency is not None:
        replay = await _reserve_idempotency_key(idempotency)
        if replay is not None:
            return replay
        reserved = True
    try:
        if request_guard is not None:
            await request_guard()
        return await _admit_submission(submission, uploads, digest, idempotency)
    except BaseException:
        # 提交没有走完（包括客户端断开时的取消）：撤销本次预留。只删尚未绑定的记录。
        if reserved:
            await _release_idempotency_key(idempotency)
        raise


async def _submission_source(
    submission: ExtractSubmission,
) -> tuple[List[UploadFile], UploadDigest]:
    """到齐的上传与它的摘要：file_url 的提交先按引用取回；调用方给了摘要就不再读上传。"""
    uploads = list(submission.uploads or [])
    url = submission.file_url.strip() if isinstance(submission.file_url, str) else ""
    if bool(uploads) == bool(url):
        raise HTTPException(status_code=422, detail="files 与 file_url 必须且只能提供一个")
    if url:
        uploads = [await fetch_remote_upload(url)]
        return uploads, await digest_uploads(uploads)
    if submission.digest is not None:
        return uploads, submission.digest
    return uploads, await digest_uploads(uploads)


def _idempotency_context(
    submission: ExtractSubmission, digest: UploadDigest
) -> Optional[Dict[str, str]]:
    """带幂等键的提交交给受理的幂等上下文；不带键回 None。"""
    key = (submission.idempotency_key or "").strip()
    if not key:
        return None
    return {
        "owner": idempotency_owner(submission.user),
        "key": key,
        "fingerprint": request_fingerprint(
            digest.combined,
            template_code=submission.template_code,
            fields=submission.fields,
            data_schema=submission.data_schema,
            cite_sources=submission.cite_sources,
            catalog=submission.catalog,
        ),
    }


async def _reserve_idempotency_key(idempotency: Dict[str, str]) -> Optional[ExtractAdmission]:
    """为这次提交预留幂等键；返回值不为 None 表示这个键已经绑定了任务，直接拿回来。"""
    claim = await idempotency_service.claim(
        owner=idempotency["owner"],
        operation=IDEMPOTENCY_OPERATION,
        key=idempotency["key"],
        fingerprint=idempotency["fingerprint"],
    )
    if claim.get("different"):
        raise CodedHTTPException(
            422, "同一幂等键对应了不同请求内容", code="IDEMPOTENCY_KEY_REUSED", title="幂等键已使用"
        )
    if claim["status"] == "in_use":
        raise CodedHTTPException(
            409, "同一幂等键的请求正在处理", code="IDEMPOTENCY_KEY_IN_USE", title="资源状态冲突"
        )
    resource_id = claim.get("resource_id")
    if resource_id:
        return ExtractAdmission(job_id=str(resource_id), replayed=True)
    return None


async def _release_idempotency_key(idempotency: Dict[str, str]) -> None:
    """撤销本次预留的占位记录。

    release 只删 resource_id 仍为空的记录：受理事务已经把占位记录绑到新 Job 上时它什么都不删。
    撤销失败只记日志，不能盖住提交本身的错误——留下的是一条 24 小时后过期的占位记录。
    """
    try:
        await idempotency_service.release(
            owner=idempotency["owner"], operation=IDEMPOTENCY_OPERATION, key=idempotency["key"]
        )
    except Exception as exc:  # noqa: BLE001 - releasing must not mask the submission outcome
        logger.warning(
            f"幂等键占位未能撤销: owner={idempotency['owner']} key={idempotency['key']} "
            f"error={type(exc).__name__}"
        )


async def _admit_submission(
    submission: ExtractSubmission,
    uploads: List[UploadFile],
    digest: UploadDigest,
    idempotency: Optional[Dict[str, str]],
) -> ExtractAdmission:
    """幂等键之外的一次提交：定下执行定义，再上传并事务受理。"""
    user = submission.user
    cite_sources = submission.cite_sources
    if not user.tenant_id:
        raise AuthorizationError("请求没有有效的租户范围")

    caller_catalog = parse_catalog(submission.catalog)
    code = (submission.template_code or "").strip()
    declaration = (
        submission.data_schema.strip()
        if isinstance(submission.data_schema, str) and submission.data_schema.strip()
        else None
    )
    short_fields = (
        submission.fields.strip()
        if isinstance(submission.fields, str) and submission.fields.strip()
        else None
    )
    if short_fields and declaration:
        raise HTTPException(status_code=422, detail="fields 与 data_schema 只提供一个")
    if short_fields:
        try:
            declaration = json.dumps({"fields": json.loads(short_fields)})
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=422, detail="fields 必须是合法JSON数组") from exc
    declaration, auto_declaration = _declaration_from_json_schema(declaration)

    configuration = (
        await configuration_service.get_published_extract_configuration_by_code(user.tenant_id, code)
        if code else None
    )
    if not configuration:
        if not declaration:
            raise HTTPException(status_code=422, detail="首次抽取必须提供 fields 或 data_schema.fields")
        if not code or code.startswith('AUTO_'):
            return await _admit_automatic_extract(
                auto_declaration, uploads, digest, user, cite_sources=cite_sources,
                idempotency=idempotency, catalog=caller_catalog,
            )
        # 没见过的模板名：以这个编码登记，本次即按登记的版本（只有字段名称）抽取（ADR-0032）
        configuration = await _register_named_template(code, auto_declaration, user)
    if code.startswith('AUTO_'):
        stored = await load_registered_contract(user.tenant_id, configuration['id'])
        if stored:
            try:
                payload = json.loads(auto_declaration) if declaration else {'fields': stored['fields']}
                if not isinstance(payload, dict):
                    raise ValueError('字段声明必须是对象')
            except (ValueError, json.JSONDecodeError) as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            if stored.get('root_instruction_version') == 'caller-authored-v1':
                payload.setdefault('root_instruction', stored.get('root_instruction'))
            if stored.get('declared_document_kind') != 'unknown':
                payload.setdefault('document_kind', stored.get('declared_document_kind'))
            return await _admit_automatic_extract(
                json.dumps(payload), uploads, digest, user, cite_sources=cite_sources,
                idempotency=idempotency, catalog=caller_catalog,
            )
    if declaration is not None and not configuration.get("accepts_caller_field_set"):
        raise HTTPException(
            status_code=422,
            detail="该配置未开启按次字段集覆盖（accepts_caller_field_set）",
        )

    revision = await configuration_service.get_revision(
        str(configuration.get("current_revision_id") or "")
    )
    if not revision:
        raise CodedHTTPException(409, "配置没有可用的已发布修订", code="TEMPLATE_CONFLICT", title="模板不可用")
    revision_definition = revision.get("definition") or {}
    if not root_instruction_of(revision_definition):
        raise HTTPException(
            status_code=422,
            detail="配置缺少整体抽取说明（root_instruction），请补填后重新发布",
        )
    # ADR-0043：只传模板编码时按已发布修订的执行配置把关目录档位。
    reject_unusable_catalog(caller_catalog, revision_definition)

    spec: Optional[Dict[str, Any]] = None
    library: List[Dict[str, Any]] = []
    if declaration is not None:
        if revision_definition.get("target", "per_doc") != "per_doc":
            raise HTTPException(
                status_code=422,
                detail="按次字段集覆盖仅支持 target=per_doc 的配置",
            )
        try:
            parsed_declaration = json.loads(declaration)
            if isinstance(parsed_declaration, dict) and 'fields' in parsed_declaration:
                parsed_declaration['fields'] = normalize_fields(parsed_declaration['fields'])
            if isinstance(parsed_declaration, dict):
                # 按名称登记的模板：调用方每次照样带登记时的整体说明；与模板一致才接受，模板为准（ADR-0032）
                parsed_declaration.pop('document_kind', None)
                given_root = parsed_declaration.pop('root_instruction', None)
                if given_root is not None and str(given_root).strip() != root_instruction_of(revision_definition):
                    raise CallerFieldSetError('该模板已有整体抽取说明，与本次传入的 root_instruction 不同；以模板为准，请去掉或改为一致')
            requested_match = parsed_declaration.get('field_resolution') if isinstance(parsed_declaration, dict) else None
            original_fields = parsed_declaration.get('fields', []) if isinstance(parsed_declaration, dict) else []
            use_approved = isinstance(requested_match, dict) and requested_match.get('mode') == 'approved_v1'
            if use_approved:
                parsed_declaration['field_resolution'] = {**requested_match, 'mode': 'hybrid_v1'}
                parsed_declaration['fields'] = [{**field, 'resolution': 'free'} for field in original_fields]
            definition = compile_caller_field_set(
                json.dumps(parsed_declaration),
                root_instruction=root_instruction_of(revision_definition),
                published_revision=revision,
                match_template=True,
            )
            matching_audit = definition.pop('field_matching', None)
            if matching_audit is not None:
                library = library_rows(matching_audit, parsed_declaration['fields'],
                                       definition['data_schema']['properties'])
            if use_approved:
                definition['data_schema'].pop('x-neoflow-field-resolution', None)
                catalog = await load_approved_catalog(user.tenant_id, configuration['id'])
                properties, matching_audit = resolve_approved(
                    original_fields, definition['data_schema']['properties'],
                    root_instruction=root_instruction_of(revision_definition),
                    document_kind='unknown', catalog=catalog,
                )
                definition['data_schema']['properties'] = properties
        except (CallerFieldSetError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        # ADR-0043：按次声明的执行配置不带档位（Normal），目录不随它生效，一律拒绝。
        reject_unusable_catalog(caller_catalog, definition)
        spec = build_execution_spec(definition, cite_sources=cite_sources)
        if matching_audit is not None:
            spec['field_matching'] = matching_audit
        try:
            resolve_extract_spec({"execution_spec": spec})
        except ExtractFailure as exc:
            raise HTTPException(status_code=422, detail=f"{exc.reason}: {exc.message}") from exc

    return await _admit_source(
        user, uploads, digest, idempotency,
        _Execution(
            configuration_id=configuration["id"], template_code=code, revision=revision, spec=spec,
            library=library, catalog=caller_catalog,
        ),
        cite_sources=cite_sources,
    )


def _job_in_progress() -> CodedHTTPException:
    """同一份内容已有在途的抽取任务（ADR-0013，对端契约行为 #2）。

    上传前的预检和事务受理的被拒共用它：对端在两种情况下拿到同一个 409 / JOB_IN_PROGRESS。
    """
    return CodedHTTPException(
        409, "同一文件存在进行中的抽取任务，请等待完成后再提交", code="JOB_IN_PROGRESS", title="任务进行中"
    )


async def _reject_in_flight_duplicate(user: CurrentUser, digest: UploadDigest) -> None:
    """上传前的在途预检：单文件提交时按内容 SHA-256 查同租户未终态任务，命中即 409；多文件拼装豁免。

    预检只为省掉一次注定被拒的上传，不是权威判定——并发提交同一份文件时，几个请求可以
    同时通过这里。权威判定在 admit_extract_request 的事务里：同一租户的受理串行执行，
    同一份内容最多建出一个 Job。内容哈希取自上传摘要，这里不再读文件。
    """
    if digest.single_content_hash is None:
        return
    document_ids = await supabase_service.list_document_ids_by_content_hash(
        user.tenant_id, digest.single_content_hash
    )
    if await supabase_service.has_in_flight_job_for_documents(user.tenant_id, document_ids):
        raise _job_in_progress()


# 受理被拒时 out_reason 的说明；公开 v1 上统一是 422 INVALID_INPUT，内部入口原样带出
_ADMISSION_REASONS = {
    "document_missing": "缺少文档",
    "execution_spec_invalid": "执行规格无效",
    "idempotency_incomplete": "幂等键缺少归属或请求指纹",
    "max_active_jobs_per_tenant": "租户的在途任务已达上限，请等待已有任务结束后再提交",
}


async def save_uploaded_document(files: List[UploadFile], user: CurrentUser) -> Dict[str, Any]:
    """Document Ingestion：一次提交一份 Document，多文件按提交顺序拼装（ADR-0012）。"""
    if not user.tenant_id:
        raise AuthorizationError("请求没有有效的租户范围")
    return await ingest_document_files(
        files, user_id=user.user_id, tenant_id=user.tenant_id
    )


async def admit_extract_job(
    *,
    user: CurrentUser,
    uploaded: Dict[str, Any],
    execution_spec: Dict[str, Any],
    configuration_id: Optional[str] = None,
    configuration_revision_id: Optional[str] = None,
    platform_invocation_id: Optional[str] = None,
    idempotency: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """事务受理一次 Extract 提交，返回 {status, job_id, document_id, reason}。

    文档已经上传。文档权限、幂等键、同内容在途冲突、活动 Job 上限与 Job 入库由
    admit_extract_request 在数据库的同一个事务里完成，这里不自己建 Job。
    被拒时不上抛，也不清理上传：清理由 _admit_source 做。
    """
    return await supabase_service.admit_extract_request({
        "p_tenant_id": user.tenant_id,
        "p_requester_id": user.user_id,
        "p_is_admin": user.is_tenant_admin(),
        "p_document_id": uploaded["document_id"],
        "p_execution_spec": execution_spec,
        "p_configuration_id": configuration_id,
        "p_configuration_revision_id": configuration_revision_id,
        "p_platform_invocation_id": platform_invocation_id,
        # 多文件拼装的提交不做同内容去重（ADR-0013）：拼装产物的哈希不作为去重依据
        "p_dedup_content_hash": not uploaded.get("assembled"),
        "p_idempotency_owner": idempotency["owner"] if idempotency else None,
        "p_idempotency_key": idempotency["key"] if idempotency else None,
        "p_request_fingerprint": idempotency["fingerprint"] if idempotency else None,
        # 带幂等上下文进来，说明本次提交已经为这个键写好了占位记录：由受理事务绑定它
        "p_idempotency_reserved": idempotency is not None,
        # 目前没有 Extract 的在途任务上限配置：不限
        "p_max_active_jobs": None,
    })


def _accepted_extract_job(result: Dict[str, Any]) -> tuple[str, str]:
    """受理结果 → (job_id, document_id)；被拒时按既有的公开 / 内部错误语义抛错。

    公开 v1 的错误码与 HTTP 状态和原来一致：同键不同内容 422 IDEMPOTENCY_KEY_REUSED，
    同键仍在受理 409 IDEMPOTENCY_KEY_IN_USE，同内容在途 409 JOB_IN_PROGRESS。
    """
    status = result.get("status")
    reason = str(result.get("reason") or "")
    if status in ("ok", "reused") and result.get("job_id"):
        return str(result["job_id"]), str(result.get("document_id") or "")
    if status == "conflict" and reason == "idempotency_key_reused_with_different_request":
        raise CodedHTTPException(
            422, "同一幂等键对应了不同请求内容", code="IDEMPOTENCY_KEY_REUSED", title="幂等键已使用"
        )
    if status == "conflict":
        raise _job_in_progress()
    if status == "in_use":
        raise CodedHTTPException(
            409, "同一幂等键的请求正在处理", code="IDEMPOTENCY_KEY_IN_USE", title="资源状态冲突"
        )
    if status == "forbidden":
        raise AuthorizationError("请求没有有效的租户范围")
    if status == "not_found":
        raise CodedHTTPException(404, "文档不存在或无权访问", code="JOB_NOT_FOUND", title="任务不存在")
    if status in ("invalid", "limit_exceeded"):
        raise HTTPException(status_code=422, detail=_ADMISSION_REASONS.get(reason, "抽取提交参数无效"))
    # 认识以外的状态一律按失败处理，不猜它建没建 Job
    raise HTTPException(status_code=500, detail="抽取受理返回了无法识别的结果")


async def _discard_unadmitted_upload(user: CurrentUser, uploaded: Dict[str, Any]) -> None:
    """清掉受理未成立的文档：数据库行和文件。

    删行走 delete_document_guarded（与受理同一把租户锁）：文档已经被未终态的 Job 引用就不删。
    受理调用出错时事务可能其实已经提交（比如响应丢失），这时文档归那个 Job，不能删；
    删行成功（或行已不在）之后才删文件。清理失败只记日志，不能盖住受理本身的错误——
    留下的只是一份没有 Job 引用的文档。
    """
    document_id = uploaded["document_id"]
    try:
        outcome = await supabase_service.delete_document_guarded(
            document_id=document_id, requester_id=user.user_id, is_admin=user.is_tenant_admin()
        )
    except Exception as exc:  # noqa: BLE001 - cleanup must not mask the admission outcome
        logger.warning(f"受理未成立的文档未能清理: document={document_id} error={type(exc).__name__}")
        return
    if outcome.get("status") == "conflict":
        return
    file_path = outcome.get("file_path") or uploaded.get("file_path")
    try:
        if file_path and os.path.exists(file_path):
            os.remove(file_path)
    except OSError as exc:
        logger.warning(f"受理未成立的文档文件未能删除: document={document_id} error={exc}")


async def _admit_source(
    user: CurrentUser,
    uploads: List[UploadFile],
    digest: UploadDigest,
    idempotency: Optional[Dict[str, str]],
    execution: _Execution,
    *,
    cite_sources: bool,
) -> ExtractAdmission:
    """在途预检 → Document Ingestion → 事务受理；受理没有成立时清理刚上传的文档。"""
    await _reject_in_flight_duplicate(user, digest)
    uploaded = await save_uploaded_document(uploads, user)
    try:
        spec, revision_id = _execution_spec_of(execution, cite_sources)
        result = await admit_extract_job(
            user=user,
            uploaded=uploaded,
            execution_spec=spec,
            configuration_id=execution.configuration_id,
            configuration_revision_id=revision_id,
            platform_invocation_id=(
                user.platform_context.invocation_id if user.platform_context else None
            ),
            idempotency=idempotency,
        )
    except HTTPException:
        await _discard_unadmitted_upload(user, uploaded)
        raise
    except ExtractFailure as exc:
        await _discard_unadmitted_upload(user, uploaded)
        status = 422 if exc.reason in ("schema_invalid", "schema_missing", "target_not_supported") else 409
        raise HTTPException(status_code=status, detail=f"{exc.reason}: {exc.message}")
    except Exception:
        await _discard_unadmitted_upload(user, uploaded)
        raise

    if result.get("status") != "ok":
        # 幂等重放拿回的是原任务，文档也是原来那一份；本次上传的文档没有 Job 引用
        await _discard_unadmitted_upload(user, uploaded)
    job_id, document_id = _accepted_extract_job(result)

    if result["status"] == "ok" and execution.library:
        # 受理之后的记账，不在受理事务里：失败也不影响已经受理的 Job
        await _record_field_library(user, execution.configuration_id, job_id, execution.library)
    return ExtractAdmission(
        job_id=job_id,
        document_id=document_id,
        template_code=execution.template_code,
        revision_id=revision_id,
        replayed=result["status"] != "ok",
    )


def _execution_spec_of(
    execution: _Execution, cite_sources: bool
) -> tuple[Optional[Dict[str, Any]], Optional[str]]:
    """(execution_spec, configuration_revision_id)：两者按路径二选一，见 _Execution。"""
    if execution.spec is not None:
        return execution.spec, None
    published_spec = build_execution_spec(
        execution.revision["definition"], cite_sources=cite_sources, catalog=execution.catalog
    )
    resolve_extract_spec({"execution_spec": published_spec})
    revision_id = execution.revision["id"]
    return published_parse_profile_spec(revision_id, published_spec), revision_id


async def _register_named_template(code, declaration, user):
    """以调用方编码登记新模板并返回已发布配置；编码被未发布或非抽取配置占用时 409，不上传。"""
    try:
        payload = json.loads(declaration)
        if not isinstance(payload, dict) or set(payload) - {"fields", "root_instruction", "document_kind"}:
            raise CallerFieldSetError("新模板只接受 fields 及可选 root_instruction/document_kind")
        registered, _ = await register_named_configuration(
            user.tenant_id, user.user_id, code, payload.get("fields"),
            root_instruction=payload.get("root_instruction"), document_kind=payload.get("document_kind"))
    except (CallerFieldSetError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if registered.get("status") != "published" or registered.get("type") != "extract":
        raise CodedHTTPException(409, f"模板编码 {code} 已被未发布或非抽取的配置占用", code="TEMPLATE_CONFLICT", title="模板不可用")
    configuration = await configuration_service.get_published_extract_configuration_by_code(user.tenant_id, code)
    if not configuration:
        raise CodedHTTPException(409, f"模板编码 {code} 登记后未能读取已发布配置，请重试", code="TEMPLATE_CONFLICT", title="模板不可用")
    return configuration


async def _record_field_library(user, configuration_id, job_id, rows):
    """新字段记入模板字段库；失败只记日志——同样的事实已冻结在任务的 field_matching 里，可以重建。"""
    if not rows:
        return
    try:
        await record_template_field_library(user.tenant_id, configuration_id, job_id, rows)
    except Exception as exc:  # noqa: BLE001 - bookkeeping must not fail an admitted job
        logger.warning(f"template field library write failed: configuration={configuration_id} job={job_id} "
                       f"rows={len(rows)} error={type(exc).__name__}")


def _declaration_from_json_schema(declaration):
    """标准 JSON Schema 转为字段声明；其他形态原样返回，交给原有校验。

    返回 (字段声明, 自动登记用声明)：根级 description 只进自动登记用声明的 root_instruction，
    按次覆盖已有模板时仍用该模板自己的整体抽取说明。
    """
    try:
        parsed = json.loads(declaration) if declaration else None
    except json.JSONDecodeError:
        return declaration, declaration
    if not looks_like_json_schema(parsed):
        return declaration, declaration
    try:
        fields, root_instruction = fields_from_json_schema(parsed)
    except CallerFieldSetError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    converted = json.dumps({"fields": fields}, ensure_ascii=False)
    if root_instruction is None:
        return converted, converted
    return converted, json.dumps({"fields": fields, "root_instruction": root_instruction}, ensure_ascii=False)


async def _admit_automatic_extract(declaration, uploads, digest, user, cite_sources=True, idempotency=None,
                                   catalog=None):
    """没有现成模板的提交：先按调用方声明登记配置（不在受理事务里），再上传并事务受理。

    登记先于受理、也不随受理回滚，这是既有行为：同一份声明再次提交时登记按合同哈希命中同一条。
    自动登记的执行配置没有档位（Normal），目录不能随它生效：带目录在登记前就拒绝（ADR-0043）。
    """
    reject_unusable_catalog(catalog, {"target": "per_doc"})
    try:
        payload = json.loads(declaration)
        if not isinstance(payload, dict) or set(payload) - {"fields", "root_instruction", "document_kind"}:
            raise CallerFieldSetError("新模板只接受 fields 及可选 root_instruction/document_kind")
        registered, contract = await register_caller_configuration(
            user.tenant_id, user.user_id, payload.get("fields"),
            root_instruction=payload.get("root_instruction"), document_kind=payload.get("document_kind"))
    except (CallerFieldSetError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    spec = build_execution_spec(contract["definition"], cite_sources=cite_sources)
    spec["caller_context"] = {"base_revision_id": registered["base_revision_id"],
                              "caller_contract_hash": contract["caller_contract_hash"],
                              "document_kind": contract["trusted_document_kind"],
                              "rule_baseline": contract.get("rule_baseline", "unlearned-v1"),
                              "root_instruction_version": contract["root_instruction_version"],
                              "root_instruction_sha256": contract["root_instruction_sha256"]}
    spec["field_matching"] = contract.get("matching_audit", {})
    resolve_extract_spec({"execution_spec": spec})
    return await _admit_source(
        user, uploads, digest, idempotency,
        _Execution(
            configuration_id=registered["configuration_id"],
            template_code="AUTO_" + contract["caller_contract_hash"][:40],
            spec=spec,
        ),
        cite_sources=cite_sources,
    )
