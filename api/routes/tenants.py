from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict
from typing import Any, Dict, List, Literal, Optional
from loguru import logger

from services.configuration_service import configuration_service
from services.tenant_service import tenant_service
from services.template_results import list_template_results
from api.dependencies.auth import get_current_user, CurrentUser, invalidate_profile_cache

router = APIRouter(prefix="/tenants", tags=["用户资料"])


class UpdateProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: Optional[str] = None


class UserProfileResponse(BaseModel):
    user_id: str
    tenant_id: Optional[str] = None
    tenant_name: Optional[str] = None
    tenant_code: Optional[str] = None
    role: str = "user"
    display_name: Optional[str] = None


class PublishedConfiguration(BaseModel):
    id: str
    name: str
    code: str
    # 只有分类 / 拆分模板带类别清单；抽取列表的响应形状不变
    rules: Optional[Dict[str, Any]] = None


@router.get("/me/profile", response_model=UserProfileResponse, include_in_schema=False)
async def get_my_profile(user: CurrentUser = Depends(get_current_user)):
    return UserProfileResponse(
        user_id=user.user_id,
        tenant_id=user.tenant_id,
        tenant_name=user.tenant_name,
        tenant_code=user.tenant_code,
        role=user.role,
        display_name=user.display_name,
    )


@router.put("/me/profile", include_in_schema=False)
async def update_my_profile(
    request: UpdateProfileRequest,
    user: CurrentUser = Depends(get_current_user)
):
    """更新显示名称。租户范围由平台或已绑定的 profile 决定，不接受调用方修改。"""
    try:
        profile = await tenant_service.update_user_profile(
            user_id=user.user_id,
            display_name=request.display_name
        )
        invalidate_profile_cache(user.user_id)
        
        return {
            "success": True,
            "message": "更新成功",
            "profile": profile
        }
    except Exception as e:
        logger.error(f"更新用户 profile 失败: {e}")
        raise HTTPException(status_code=500, detail="更新失败，请稍后重试")


@router.get(
    "/me/templates", response_model=List[PublishedConfiguration],
    response_model_exclude_unset=True, include_in_schema=False,
)
async def list_my_published_configurations(
    type: Literal["extract", "classify", "split", "review"] = "extract",
    user: CurrentUser = Depends(get_current_user),
):
    """List only executable configurations of one type in the authenticated user's tenant."""
    if not user.tenant_id:
        return []
    configurations = await configuration_service.list_configurations(
        tenant_id=user.tenant_id, status="published", type=type
    )
    published = [
        item for item in configurations
        if item.get("tenant_id") == user.tenant_id
        and item.get("status") == "published"
        and item.get("type") == type
        and item.get("current_revision_id")
        and item.get("id")
        and item.get("name")
        and item.get("code")
    ]
    listed = [{"id": item["id"], "name": item["name"], "code": item["code"]} for item in published]
    if type != "extract":
        for entry, item in zip(listed, published):
            revision = await configuration_service.get_revision(item["current_revision_id"])
            entry["rules"] = ((revision or {}).get("definition") or {}).get(type)
    return listed


@router.get("/me/templates/{configuration_key}", include_in_schema=False)
async def get_my_template_detail(
    configuration_key: str,
    user: CurrentUser = Depends(get_current_user)
):
    if not user.tenant_id:
        raise HTTPException(status_code=400, detail="请求缺少有效租户范围")

    configuration = await configuration_service.resolve_extraction_configuration(
        user.tenant_id, configuration_key
    )

    if not configuration:
        raise HTTPException(status_code=404, detail="配置不存在")

    return configuration


@router.get("/me/templates/{configuration_key}/results", include_in_schema=False)
async def list_my_template_results(
    configuration_key: str,
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    q: Optional[str] = Query(None, max_length=200),
    user: CurrentUser = Depends(get_current_user),
):
    """结果表：该模板下每份文档最近一次抽取；普通成员只看自己发起的。"""
    if not user.tenant_id:
        raise HTTPException(status_code=400, detail="请求缺少有效租户范围")

    configuration = await configuration_service.resolve_extraction_configuration(
        user.tenant_id, configuration_key
    )
    if not configuration:
        raise HTTPException(status_code=404, detail="配置不存在")

    return await list_template_results(
        tenant_id=user.tenant_id,
        configuration_id=str(configuration["id"]),
        created_by=None if user.is_tenant_admin() else user.user_id,
        page=page,
        limit=limit,
        q=q,
    )
