"""配置服务 - Project / Configuration / Configuration Revision 领域模型"""

import re
from copy import deepcopy
from datetime import datetime, timezone
from typing import Optional, Dict, Any, List

from loguru import logger
from config.settings import settings

from services.base import SupabaseClientMixin
from services.category_rules import CategoryRulesError, normalize_rules
from services.extract_configuration import (
    ExtractConfigurationError,
    empty_extract_definition,
    merge_extract_definition,
    validate_extract_definition,
)
from services.review_rules import ReviewRulesError, normalize_review_rules

CONFIGURATION_TYPES = ("extract", "classify", "split", "review", "composite")

DEFAULT_PROJECT_NAME = "默认项目"

FIELD_DEFAULTS: Dict[str, Any] = {
    "field_label": "",
    "field_type": "text",
    "extraction_hint": "",
    "sort_order": 0,
    "is_required": False,
    "default_value": None,
    "source_doc_type": None,
}

PARSE_DEFAULTS: Dict[str, Any] = {
    "backend": settings.DEFAULT_PARSER_BACKEND,
    "model_version": "pipeline",
    "method": "auto",
    "effort": "medium",
    "language": "ch",
    "enable_formula": True,
    "enable_table": True,
    "remove_watermark": False,
    "watermark_keywords": [],
    "page_ranges": None,
    "extra_formats": [],
    # 单次提交的 MinerU 轮询上限（下限：页数多的 PDF 由适配器按页放大，见 task_timeout_seconds）；
    # 解析参数里的值会盖过 Settings 默认，
    # 须与 Settings.MINERU_PARSE_TIMEOUT_SECONDS 保持一致（有对齐测试）。
    "timeout_seconds": 300,
    "poll_interval_seconds": 5,
}

CLASSIFY_DEFAULTS: Dict[str, Any] = {
    "categories": [],
    "instructions": None,
    "max_pages": None,
}

SPLIT_DEFAULTS: Dict[str, Any] = {
    "categories": [],
    "allow_uncategorized": "include",
    "instructions": None,
}

DEFAULT_DEFINITION: Dict[str, Any] = {
    "fields": [],
    "extraction_prompt": None,
    "parse": deepcopy(PARSE_DEFAULTS),
    "classify": deepcopy(CLASSIFY_DEFAULTS),
    "split": deepcopy(SPLIT_DEFAULTS),
}

SECTION_KEYS = ("parse", "classify", "split", "review")


class ConfigurationError(Exception):
    pass


class ConfigurationNotFound(ConfigurationError):
    pass


class ConfigurationStateError(ConfigurationError):
    pass


class ConfigurationValidationError(ConfigurationStateError):
    """Configuration content is invalid (HTTP 422), not a lifecycle conflict."""


class ConfigurationHasJobReferences(ConfigurationError):
    """配置的修订仍被历史 Processing Job 引用；需 force 才能删除（引用会被置空）"""

    def __init__(self, job_count: int):
        self.job_count = job_count
        super().__init__(f"该配置的修订仍被 {job_count} 个历史任务引用")


def _validated_extract_definition(definition: Any) -> Dict[str, Any]:
    try:
        return validate_extract_definition(definition)
    except ExtractConfigurationError as exc:
        raise ConfigurationValidationError(str(exc)) from exc


def _merged_extract_definition(base: Any, patch: Any) -> Dict[str, Any]:
    try:
        return merge_extract_definition(base, patch)
    except ExtractConfigurationError as exc:
        raise ConfigurationValidationError(str(exc)) from exc


def _definition_for_type(
    config_type: str, definition: Dict[str, Any], *, allow_empty: bool,
) -> Dict[str, Any]:
    """分类 / 拆分 / 审核的规则按类型校验并归一（草稿允许还没有条目）；其他类型原样返回。"""
    if config_type not in ("classify", "split", "review"):
        return definition
    try:
        if config_type == "review":
            # review 不在 DEFAULT_DEFINITION 里（那份默认值对应迁移 021 的旧模板列），缺省按空清单处理。
            section = definition.get(config_type)
            rules = normalize_review_rules({} if section is None else section, allow_empty=allow_empty)
        else:
            rules = normalize_rules(config_type, definition.get(config_type), allow_empty=allow_empty)
    except (CategoryRulesError, ReviewRulesError) as exc:
        raise ConfigurationValidationError(exc.message) from exc
    return {**definition, config_type: rules}


def normalize_field(field: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    field = field or {}
    normalized = dict(FIELD_DEFAULTS)
    normalized.update({k: v for k, v in field.items()})
    return normalized


def normalize_definition(definition: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """
    归一化 Configuration definition：
    - 补齐已知键的默认值
    - fields 逐项归一化；历史 Revision 的死键安全忽略
    - parse / classify / split / review 子对象合并而非整体替换
    - 保留未知键（供后续能力扩展）
    """
    base = deepcopy(DEFAULT_DEFINITION)
    for key, value in (definition or {}).items():
        if key in {"examples", "cleaner_module"}:
            continue
        if key == "fields":
            base["fields"] = [normalize_field(item) for item in (value or [])]
        elif key in SECTION_KEYS and isinstance(value, dict):
            section = dict(base.get(key) or {})
            section.update(value)
            base[key] = section
        else:
            base[key] = value
    return base


def merge_definition(
    base: Optional[Dict[str, Any]],
    patch: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """
    将补丁合并进已有 definition：
    - fields 为整体替换
    - parse / classify / split / review 为子对象合并
    - 其余键直接覆盖（含显式 None，用于清空可空字段）
    """
    merged = normalize_definition(base)
    for key, value in (patch or {}).items():
        if key in {"examples", "cleaner_module"}:
            continue
        if key in SECTION_KEYS and isinstance(value, dict):
            section = dict(merged.get(key) or {})
            section.update(value)
            merged[key] = section
        elif key == "fields" and value is not None:
            merged["fields"] = [normalize_field(item) for item in value]
        else:
            merged[key] = value
    return merged


def build_extraction_config(
    configuration: Dict[str, Any],
    definition: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    把 Configuration + 选定 Revision definition 组装成执行视图。

    这是工作流读取配置的唯一形态：字段、prompt 与各能力参数都在这里归一化。
    """
    selected = definition if definition is not None else configuration.get("draft_definition")
    if configuration.get("type") == "extract":
        validated = _validated_extract_definition(selected)
        return {
            **{key: configuration.get(key) for key in (
                "id", "tenant_id", "project_id", "name", "code", "description", "type", "status"
            )},
            "revision_id": configuration.get("current_revision_id"),
            **validated,
        }
    definition = normalize_definition(selected)
    return {
        "id": configuration["id"],
        "tenant_id": configuration.get("tenant_id"),
        "project_id": configuration.get("project_id"),
        "name": configuration.get("name"),
        "code": configuration.get("code"),
        "description": configuration.get("description"),
        "type": configuration.get("type"),
        "status": configuration.get("status"),
        "revision_id": configuration.get("current_revision_id"),
        "fields": definition["fields"],
        "extraction_prompt": definition["extraction_prompt"],
        "parse": definition["parse"],
        "classify": definition["classify"],
        "split": definition["split"],
    }


class ConfigurationService(SupabaseClientMixin):

    _instance: Optional['ConfigurationService'] = None
    _client = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    async def get_project(self, project_id: str) -> Optional[Dict[str, Any]]:
        try:
            result = await self._run_sync(
                lambda: self._get_client().table("projects").select("*").eq("id", project_id).execute()
            )
            return result.data[0] if result.data else None
        except Exception as e:
            logger.error(f"获取项目失败: {e}")
            return None

    async def get_default_project(self, tenant_id: str) -> Optional[Dict[str, Any]]:
        try:
            result = await self._run_sync(
                lambda: self._get_client().table("projects").select("*")
                .eq("tenant_id", tenant_id)
                .eq("is_default", True)
                .execute()
            )
            return result.data[0] if result.data else None
        except Exception as e:
            logger.error(f"获取默认项目失败: {e}")
            return None

    async def ensure_default_project(self, tenant_id: str) -> Dict[str, Any]:
        """
        获取或创建租户默认项目（最小 Project 实现）。

        并发创建时依赖唯一索引兜底：插入冲突后回读。
        """
        existing = await self.get_default_project(tenant_id)
        if existing:
            return existing

        try:
            result = await self._run_sync(
                lambda: self._get_client().table("projects").insert({
                    "tenant_id": tenant_id,
                    "name": DEFAULT_PROJECT_NAME,
                    "description": "租户默认项目（Configuration 的默认归属）",
                    "is_default": True,
                }).execute()
            )
            if result.data:
                return result.data[0]
        except Exception as e:
            logger.warning(f"创建默认项目失败，尝试回读: {e}")

        existing = await self.get_default_project(tenant_id)
        if existing:
            return existing
        raise ConfigurationError("无法为租户创建默认项目")

    async def list_configurations(
        self,
        tenant_id: Optional[str] = None,
        project_id: Optional[str] = None,
        status: Optional[str] = None,
        type: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """列出配置，带当前修订号；数据库错误向上抛出，避免被当成空配置。"""
        # 与 configuration_revisions 之间有两条外键，要指明走当前修订那条
        query = self._get_client().table("configurations").select(
            "*", "current:configuration_revisions!configurations_current_revision_id_fkey(revision_number)"
        )
        if tenant_id:
            query = query.eq("tenant_id", tenant_id)
        if project_id:
            query = query.eq("project_id", project_id)
        if status:
            query = query.eq("status", status)
        if type:
            query = query.eq("type", type)
        query = query.order("created_at", desc=True)
        try:
            result = await self._run_sync(query.execute)
        except Exception as exc:
            logger.error(f"列出配置失败: {exc}")
            raise
        rows = result.data or []
        for row in rows:
            row["current_revision_number"] = (row.pop("current", None) or {}).get("revision_number")
        return rows

    async def get_configuration(self, configuration_id: str) -> Optional[Dict[str, Any]]:
        try:
            result = await self._run_sync(
                lambda: self._get_client().table("configurations").select("*")
                .eq("id", configuration_id)
                .execute()
            )
            return result.data[0] if result.data else None
        except Exception as e:
            logger.error(f"获取配置失败: {e}")
            return None

    async def get_configuration_detail(self, configuration_id: str) -> Optional[Dict[str, Any]]:
        configuration = await self.get_configuration(configuration_id)
        if not configuration:
            return None

        detail = dict(configuration)
        revision = None
        if configuration.get("current_revision_id"):
            revision = await self.get_revision(configuration["current_revision_id"])
        detail["current_revision"] = revision
        return detail

    _UUID_RE = re.compile(
        r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
        re.IGNORECASE,
    )

    async def _definition_for(
        self,
        configuration: Dict[str, Any],
        revision_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if revision_id:
            revision = await self.get_revision(str(revision_id))
            if revision and revision.get("configuration_id") == configuration["id"]:
                return revision.get("definition") or {}
        if configuration.get("current_revision_id"):
            revision = await self.get_revision(configuration["current_revision_id"])
            if revision:
                return revision.get("definition") or {}
        return configuration.get("draft_definition") or {}

    async def _get_extract_configuration_by_field(
        self,
        tenant_id: str,
        field: str,
        value: Any,
    ) -> Optional[Dict[str, Any]]:
        try:
            result = await self._run_sync(
                lambda: self._get_client().table("configurations").select("*")
                .eq("tenant_id", tenant_id)
                .eq(field, value)
                .eq("type", "extract")
                .limit(1)
                .execute()
            )
            return result.data[0] if result.data else None
        except Exception as e:
            logger.error(f"按 {field} 解析配置失败: {e}")
            return None

    async def get_published_extract_configuration_by_code(
        self,
        tenant_id: str,
        code: str,
    ) -> Optional[Dict[str, Any]]:
        """Resolve the public Extract selector without ID/name fallbacks."""
        return await self.get_published_configuration_by_code(tenant_id, code, "extract")

    async def get_published_configuration_by_code(
        self,
        tenant_id: str,
        code: str,
        config_type: str,
    ) -> Optional[Dict[str, Any]]:
        """按 code 取某一类型的已发布配置（公开接口的 template_code）。

        ``code`` is the only stable selector accepted by the public endpoints.
        Keep the lifecycle predicates here so callers cannot accidentally run a
        draft, archived, or other-type configuration.
        """
        normalized_tenant = str(tenant_id or "").strip()
        normalized_code = str(code or "").strip()
        if not normalized_tenant or not normalized_code:
            return None
        try:
            result = await self._run_sync(
                lambda: self._get_client().table("configurations").select("*")
                .eq("tenant_id", normalized_tenant)
                .eq("code", normalized_code)
                .eq("type", config_type)
                .eq("status", "published")
                .not_.is_("current_revision_id", "null")
                .limit(1)
                .execute()
            )
            return result.data[0] if result.data else None
        except Exception as exc:
            logger.error("按公开 template_code 获取已发布配置失败: {}", exc)
            raise

    async def resolve_extraction_configuration(
        self,
        tenant_id: Optional[str],
        key: Optional[str],
    ) -> Optional[Dict[str, Any]]:
        """
        按租户解析一个抽取配置引用。

        key 依次尝试：Configuration ID、code、name。
        """
        if not tenant_id or not key:
            return None

        configuration = None
        if self._UUID_RE.match(str(key)):
            candidate = await self.get_configuration(str(key))
            if candidate and candidate.get("tenant_id") == tenant_id:
                configuration = candidate

        if not configuration:
            configuration = await self._get_extract_configuration_by_field(
                tenant_id, "code", key
            )
        if not configuration:
            configuration = await self._get_extract_configuration_by_field(
                tenant_id, "name", key
            )
        if not configuration:
            return None

        definition = await self._definition_for(configuration)
        return build_extraction_config(configuration, definition)

    async def create_configuration(
        self,
        data: Dict[str, Any],
        created_by: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        创建 draft 配置（不产生 Revision，发布时才生成）。

        未指定 project_id 时归属租户默认项目。
        """
        tenant_id = data.get("tenant_id")
        if not tenant_id:
            raise ConfigurationError("缺少 tenant_id")

        project_id = data.get("project_id")
        if project_id:
            project = await self.get_project(project_id)
            if not project or project.get("tenant_id") != tenant_id:
                raise ConfigurationStateError("项目不存在或不属于该租户")
        else:
            project = await self.ensure_default_project(tenant_id)
            project_id = project["id"]

        config_type = data.get("type") or "extract"
        if config_type not in CONFIGURATION_TYPES:
            raise ConfigurationStateError(f"不支持的配置类型: {config_type}")

        raw_definition = data.get("definition")
        if config_type == "extract":
            definition = _validated_extract_definition(
                empty_extract_definition() if raw_definition is None or raw_definition == {} else raw_definition
            )
        else:
            definition = _definition_for_type(
                config_type, normalize_definition(raw_definition), allow_empty=True)

        payload = {
            "tenant_id": tenant_id,
            "project_id": project_id,
            "name": data["name"],
            "code": data.get("code"),
            "description": data.get("description"),
            "type": config_type,
            "status": "draft",
            "draft_definition": definition,
            "created_by": created_by,
        }

        try:
            result = await self._run_sync(
                lambda: self._get_client().table("configurations").insert(payload).execute()
            )
        except Exception as e:
            logger.error(f"创建配置失败: {e}")
            raise

        return result.data[0] if result.data else {}

    async def update_configuration(
        self,
        configuration_id: str,
        data: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        更新 draft 配置；已发布配置的 definition 变更会回到 draft，
        待下次发布生成新 Revision（不修改任何历史 Revision）。
        """
        configuration = await self.get_configuration(configuration_id)
        if not configuration:
            raise ConfigurationNotFound("配置不存在")
        if configuration["status"] == "archived":
            raise ConfigurationStateError("已归档的配置不可修改")

        payload: Dict[str, Any] = {}
        for key in ("name", "code", "description", "type", "accepts_caller_field_set"):
            if data.get(key) is not None:
                payload[key] = data[key]

        if data.get("type") is not None and data["type"] not in CONFIGURATION_TYPES:
            raise ConfigurationStateError(f"不支持的配置类型: {data['type']}")

        effective_type = data.get("type") or configuration.get("type")
        if "definition" in data:
            if effective_type == "extract":
                payload["draft_definition"] = _merged_extract_definition(
                    configuration.get("draft_definition"), data["definition"],
                )
            elif data["definition"] is not None:
                payload["draft_definition"] = _definition_for_type(
                    effective_type,
                    merge_definition(configuration.get("draft_definition"), data["definition"]),
                    allow_empty=True,
                )
            if "draft_definition" in payload and configuration["status"] == "published":
                payload["status"] = "draft"
        elif effective_type == "extract" and configuration.get("type") != "extract":
            payload["draft_definition"] = _validated_extract_definition(configuration.get("draft_definition"))
            if configuration["status"] == "published":
                payload["status"] = "draft"

        if not payload:
            return configuration

        try:
            result = await self._run_sync(
                lambda: self._get_client().table("configurations").update(payload)
                .eq("id", configuration_id)
                .execute()
            )
        except Exception as e:
            logger.error(f"更新配置失败: {e}")
            raise

        return result.data[0] if result.data else {**configuration, **payload}

    async def publish_configuration(
        self,
        configuration_id: str,
        created_by: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        发布 draft 配置：由 draft_definition 生成不可变 Revision 并更新指针。
        """
        configuration = await self.get_configuration(configuration_id)
        if not configuration:
            raise ConfigurationNotFound("配置不存在")
        if configuration["status"] == "archived":
            raise ConfigurationStateError("已归档的配置不可发布")
        if configuration["status"] == "published":
            raise ConfigurationStateError("配置已发布且无待发布的修改")

        from services.job_runner import job_runner

        if configuration.get("type") not in job_runner.handlers:
            raise ConfigurationStateError(
                f"配置类型 {configuration.get('type')} 尚未实现，暂不可发布"
            )

        definition = (
            _validated_extract_definition(configuration.get("draft_definition"))
            if configuration.get("type") == "extract"
            else _definition_for_type(
                configuration["type"],
                normalize_definition(configuration.get("draft_definition")),
                allow_empty=False,
            )
        )
        if configuration.get("type") == "extract":
            definition = deepcopy(definition)
            definition.setdefault("extraction_strategy", "full_document")
            root_instruction = definition.get("root_instruction")
            if not isinstance(root_instruction, str) or not root_instruction.strip():
                raise ConfigurationStateError(
                    "Extract 定义不可发布——缺少整体抽取说明（root_instruction），请填写后重试"
                )
            definition["data_schema"]["description"] = root_instruction
        if configuration.get("type") == "extract":
            from services.extract_service import (
                ExtractFailure,
                build_execution_spec,
                resolve_extract_spec,
            )

            try:
                resolve_extract_spec({"execution_spec": build_execution_spec(definition)})
            except ExtractFailure as exc:
                raise ConfigurationStateError(
                    f"Extract 定义不可发布——{exc.reason}: {exc.message}"
                )
        revision_number = await self._next_revision_number(configuration_id)
        published_at = datetime.now(timezone.utc).isoformat()

        try:
            revision_result = await self._run_sync(
                lambda: self._get_client().table("configuration_revisions").insert({
                    "configuration_id": configuration_id,
                    "revision_number": revision_number,
                    "definition": definition,
                    "created_by": created_by,
                    "published_at": published_at,
                }).execute()
            )
            revision = revision_result.data[0] if revision_result.data else {}

            update_result = await self._run_sync(
                lambda: self._get_client().table("configurations").update({
                    "status": "published",
                    "current_revision_id": revision.get("id"),
                }).eq("id", configuration_id).execute()
            )
        except Exception as e:
            logger.error(f"发布配置失败: {e}")
            raise

        updated = update_result.data[0] if update_result.data else {
            **configuration,
            "status": "published",
            "current_revision_id": revision.get("id"),
        }
        return {"configuration": updated, "revision": revision}

    async def archive_configuration(self, configuration_id: str) -> Dict[str, Any]:
        """归档配置（幂等）；归档后不可再修改或发布。"""
        configuration = await self.get_configuration(configuration_id)
        if not configuration:
            raise ConfigurationNotFound("配置不存在")
        if configuration["status"] == "archived":
            return configuration

        try:
            result = await self._run_sync(
                lambda: self._get_client().table("configurations").update({
                    "status": "archived",
                }).eq("id", configuration_id).execute()
            )
        except Exception as e:
            logger.error(f"归档配置失败: {e}")
            raise

        return result.data[0] if result.data else {**configuration, "status": "archived"}

    async def count_jobs_referencing_configuration(self, configuration_id: str) -> int:
        """统计引用了该配置的 Processing Job 数量（删除前的审计链检查）。

        两路合计、互不重叠：模版分支 Job 经 Revision 引用计数；覆盖分支 Job
        （只冻结 execution_spec、configuration_revision_id 为 NULL，ADR-0015）
        经 configuration_id 计数——只数 revision 为空的 Job 避免模版分支双重计数。
        """
        revisions = await self._run_sync(
            lambda: self._get_client()
            .table("configuration_revisions")
            .select("id")
            .eq("configuration_id", configuration_id)
            .execute()
        )
        revision_ids = [item["id"] for item in (revisions.data or [])]
        total = 0
        if revision_ids:
            jobs = await self._run_sync(
                lambda: self._get_client()
                .table("processing_jobs")
                .select("job_id", count="exact")
                .in_("configuration_revision_id", revision_ids)
                .execute()
            )
            total += jobs.count or 0

        override_jobs = await self._run_sync(
            lambda: self._get_client()
            .table("processing_jobs")
            .select("job_id", count="exact")
            .eq("configuration_id", configuration_id)
            .is_("configuration_revision_id", "null")
            .execute()
        )
        total += override_jobs.count or 0
        return total

    async def delete_configuration(self, configuration_id: str, force: bool = False) -> Dict[str, Any]:
        """删除配置：修订级联删除，历史 Job/结果上的修订引用被数据库置空。

        修订仍被 Job 引用时默认拒绝（保留审计链）；force=True 才放行。
        """
        configuration = await self.get_configuration(configuration_id)
        if not configuration:
            raise ConfigurationNotFound("配置不存在")

        job_count = await self.count_jobs_referencing_configuration(configuration_id)
        if job_count > 0 and not force:
            raise ConfigurationHasJobReferences(job_count)

        try:
            await self._run_sync(
                lambda: self._get_client()
                .table("configurations")
                .delete()
                .eq("id", configuration_id)
                .execute()
            )
        except Exception as e:
            logger.error(f"删除配置失败: {e}")
            raise

        return {
            "configuration_id": configuration_id,
            "deleted": True,
            "detached_job_count": job_count,
        }

    async def _next_revision_number(self, configuration_id: str) -> int:
        """取下一个 Revision 序号（唯一约束兜底并发）。"""
        try:
            result = await self._run_sync(
                lambda: self._get_client().table("configuration_revisions")
                .select("revision_number")
                .eq("configuration_id", configuration_id)
                .order("revision_number", desc=True)
                .limit(1)
                .execute()
            )
            if result.data:
                return int(result.data[0]["revision_number"]) + 1
        except Exception as e:
            logger.error(f"获取 Revision 序号失败: {e}")
        return 1

    async def list_revisions(self, configuration_id: str) -> List[Dict[str, Any]]:
        """列出配置的所有 Revision（新→旧）；数据库错误向上抛出。"""
        result = await self._run_sync(
            lambda: self._get_client().table("configuration_revisions").select("*")
            .eq("configuration_id", configuration_id)
            .order("revision_number", desc=True)
            .execute()
        )
        return result.data or []

    async def list_revision_ids(self, configuration_ids: List[str]) -> List[str]:
        if not configuration_ids:
            return []
        result = await self._run_sync(
            lambda: self._get_client().table("configuration_revisions").select("id")
            .in_("configuration_id", configuration_ids)
            .execute()
        )
        return [str(row["id"]) for row in (result.data or []) if row.get("id")]

    async def get_revision(self, revision_id: str) -> Optional[Dict[str, Any]]:
        try:
            result = await self._run_sync(
                lambda: self._get_client().table("configuration_revisions").select("*")
                .eq("id", revision_id)
                .execute()
            )
            return result.data[0] if result.data else None
        except Exception as e:
            logger.error(f"获取 Revision 失败: {e}")
            return None


configuration_service = ConfigurationService()
