from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from services.configuration_service import (
    configuration_service,
    ConfigurationNotFound,
    ConfigurationStateError,
    ConfigurationValidationError,
    ConfigurationHasJobReferences,
)
from services.extract_configuration import ExtractConfigurationError
from services.verbatim_evidence import check_proposals
from services.verbatim_proposals import propose_verbatim_fields
from api.dependencies.auth import get_current_user, CurrentUser
from api.exceptions import AuthorizationError

router = APIRouter(prefix="/admin/configurations", tags=["配置管理"])

ConfigurationType = Literal["extract", "classify", "split", "review", "composite"]


class ConfigurationFieldModel(BaseModel):
    model_config = ConfigDict(extra="allow")

    field_key: str
    field_label: str
    field_type: Literal["text", "date", "number", "boolean"] = "text"
    extraction_hint: str = ""
    sort_order: int = 0
    is_required: bool = False
    default_value: Optional[str] = None
    source_doc_type: Optional[str] = None


class ConfigurationDefinitionModel(BaseModel):
    model_config = ConfigDict(extra="allow")

    data_schema: Optional[Dict[str, Any]] = None
    target: Optional[str] = None
    ui: Optional[Dict[str, Any]] = None
    extraction_strategy: Optional[Literal["full_document", "source_page_routed", "agentic_source_page_routed"]] = None

    fields: List[ConfigurationFieldModel] = Field(default_factory=list)
    extraction_prompt: Optional[str] = None
    classify: Dict[str, Any] = Field(default_factory=dict)
    split: Dict[str, Any] = Field(default_factory=dict)
    review: Dict[str, Any] = Field(default_factory=dict)


class CreateConfigurationRequest(BaseModel):
    name: str
    tenant_id: Optional[str] = None
    project_id: Optional[str] = None
    code: Optional[str] = None
    description: Optional[str] = None
    type: ConfigurationType = "extract"
    definition: Optional[ConfigurationDefinitionModel] = None


class UpdateConfigurationRequest(BaseModel):
    name: Optional[str] = None
    code: Optional[str] = None
    description: Optional[str] = None
    type: Optional[ConfigurationType] = None
    definition: Optional[ConfigurationDefinitionModel] = None
    accepts_caller_field_set: Optional[bool] = None


class VerbatimProposalRequest(BaseModel):
    definition: Dict[str, Any]
    configuration_id: Optional[str] = None


def _require_admin(user: CurrentUser) -> None:
    if not user.is_tenant_admin():
        raise AuthorizationError("仅管理员可访问此接口")


def _resolve_tenant_id(request_tenant_id: Optional[str], user: CurrentUser) -> str:
    if user.is_super_admin():
        tenant_id = request_tenant_id or user.tenant_id
        if not tenant_id:
            raise HTTPException(status_code=400, detail="super_admin 需指定 tenant_id")
        return tenant_id

    if request_tenant_id and request_tenant_id != user.tenant_id:
        raise AuthorizationError("无权访问其他租户的配置")
    if not user.tenant_id:
        raise HTTPException(status_code=400, detail="当前用户未关联租户")
    return user.tenant_id


async def _require_configuration_access(configuration_id: str, user: CurrentUser) -> Dict[str, Any]:
    configuration = await configuration_service.get_configuration(configuration_id)
    if not configuration:
        raise HTTPException(status_code=404, detail="配置不存在")
    if not user.can_access_tenant(configuration["tenant_id"]):
        raise AuthorizationError("无权访问该配置")
    return configuration


@router.get("")
async def list_configurations(
    tenant_id: Optional[str] = Query(None, description="按租户过滤（仅 super_admin 有效）"),
    project_id: Optional[str] = Query(None, description="按项目过滤"),
    status: Optional[str] = Query(None, description="draft / published / archived"),
    type: Optional[str] = Query(None, description="parse / extract / classify / split / composite"),
    user: CurrentUser = Depends(get_current_user),
):
    """列出配置：成员不可见其他租户；super_admin 可跨租户查询。"""
    _require_admin(user)

    if user.is_super_admin():
        effective_tenant_id = tenant_id
    else:
        effective_tenant_id = user.tenant_id

    return await configuration_service.list_configurations(
        tenant_id=effective_tenant_id,
        project_id=project_id,
        status=status,
        type=type,
    )


@router.post("", status_code=201)
async def create_configuration(
    request: CreateConfigurationRequest,
    user: CurrentUser = Depends(get_current_user),
):
    """创建 draft 配置（未指定项目时归入租户默认项目，发布前不产生 Revision）。"""
    _require_admin(user)

    tenant_id = _resolve_tenant_id(request.tenant_id, user)
    payload = request.model_dump(exclude_unset=True)
    payload["tenant_id"] = tenant_id

    try:
        configuration = await configuration_service.create_configuration(
            payload,
            created_by=user.user_id,
        )
    except ConfigurationValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ConfigurationStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"success": True, "data": configuration}


@router.post("/verbatim-proposals")
async def preview_verbatim_proposals(
    request: VerbatimProposalRequest,
    model: bool = Query(False, description="传 1 时额外用模型判定，并按合并表给出结论"),
    user: CurrentUser = Depends(get_current_user),
):
    """只读建议：判断 definition 顶层 string 字段是否应标记 x-neoflow-verbatim；不落库、不改配置。

    给了 configuration_id 时，提名的字段还要用该模板跑过的真实结果核对，每次都照抄原文才建议标记。
    """
    _require_admin(user)
    configuration = (
        await _require_configuration_access(request.configuration_id, user) if request.configuration_id else None
    )

    try:
        result = await propose_verbatim_fields(request.definition, use_model=model)
        return await check_proposals(result, request.definition, configuration) if configuration else result
    except ExtractConfigurationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/{configuration_id}")
async def get_configuration(
    configuration_id: str,
    user: CurrentUser = Depends(get_current_user),
):
    """获取配置详情（含当前已发布 Revision）。"""
    _require_admin(user)
    await _require_configuration_access(configuration_id, user)
    return await configuration_service.get_configuration_detail(configuration_id)


@router.put("/{configuration_id}")
async def update_configuration(
    configuration_id: str,
    request: UpdateConfigurationRequest,
    user: CurrentUser = Depends(get_current_user),
):
    """
    更新 draft 配置。

    已发布配置的 definition 一旦变更即回到 draft，下次发布会生成新 Revision；
    历史 Revision 永不被修改。
    """
    _require_admin(user)
    await _require_configuration_access(configuration_id, user)

    data = request.model_dump(exclude_unset=True)
    if not data:
        raise HTTPException(status_code=400, detail="无有效更新字段")

    try:
        updated = await configuration_service.update_configuration(configuration_id, data)
    except ConfigurationNotFound:
        raise HTTPException(status_code=404, detail="配置不存在")
    except ConfigurationValidationError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except ConfigurationStateError as e:
        raise HTTPException(status_code=409, detail=str(e))

    return {"success": True, "data": updated}


@router.post("/{configuration_id}/publish")
async def publish_configuration(
    configuration_id: str,
    user: CurrentUser = Depends(get_current_user),
):
    """发布配置：由 draft 定义生成不可变 Revision 并指向它。"""
    _require_admin(user)
    await _require_configuration_access(configuration_id, user)

    try:
        result = await configuration_service.publish_configuration(
            configuration_id,
            created_by=user.user_id,
        )
    except ConfigurationNotFound:
        raise HTTPException(status_code=404, detail="配置不存在")
    except ConfigurationValidationError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except ConfigurationStateError as e:
        raise HTTPException(status_code=409, detail=str(e))

    return {"success": True, "data": result}


@router.post("/{configuration_id}/archive")
async def archive_configuration(
    configuration_id: str,
    user: CurrentUser = Depends(get_current_user),
):
    """归档配置；归档后不可修改或发布（幂等）。"""
    _require_admin(user)
    await _require_configuration_access(configuration_id, user)

    try:
        configuration = await configuration_service.archive_configuration(configuration_id)
    except ConfigurationNotFound:
        raise HTTPException(status_code=404, detail="配置不存在")

    return {"success": True, "data": configuration}


@router.delete("/{configuration_id}")
async def delete_configuration(
    configuration_id: str,
    force: bool = Query(False, description="修订被历史任务引用时也强制删除（引用将被置空，审计链不可恢复）"),
    user: CurrentUser = Depends(get_current_user),
):
    """删除配置：修订级联删除；被引用时默认 409，force=true 放行并置空引用。"""
    _require_admin(user)
    await _require_configuration_access(configuration_id, user)

    try:
        result = await configuration_service.delete_configuration(configuration_id, force=force)
    except ConfigurationNotFound:
        raise HTTPException(status_code=404, detail="配置不存在")
    except ConfigurationHasJobReferences as e:
        raise HTTPException(
            status_code=409,
            detail={
                "message": f"该配置的修订仍被 {e.job_count} 个历史任务引用，删除后这些任务的配置信息将不可追溯。",
                "job_count": e.job_count,
                "code": "configuration_has_job_references",
            },
        ) from e

    return {"success": True, "data": result}


@router.get("/{configuration_id}/revisions")
async def list_revisions(
    configuration_id: str,
    user: CurrentUser = Depends(get_current_user),
):
    """列出配置的发布修订历史（新→旧）。"""
    _require_admin(user)
    await _require_configuration_access(configuration_id, user)
    return await configuration_service.list_revisions(configuration_id)


@router.get("/{configuration_id}/revisions/{revision_id}")
async def get_revision(
    configuration_id: str,
    revision_id: str,
    user: CurrentUser = Depends(get_current_user),
):
    """读取单个不可变 Revision。"""
    _require_admin(user)
    await _require_configuration_access(configuration_id, user)

    revision = await configuration_service.get_revision(revision_id)
    if not revision or revision.get("configuration_id") != configuration_id:
        raise HTTPException(status_code=404, detail="修订不存在")

    return revision
