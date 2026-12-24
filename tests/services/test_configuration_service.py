"""ConfigurationService 生命周期测试 — 使用内存版 PostgREST fake，不依赖数据库。"""

import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import pytest

from services.configuration_service import (
    ConfigurationService,
    ConfigurationStateError,
    ConfigurationValidationError,
    build_extraction_config,
    merge_definition,
    normalize_definition,
)

TENANT_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
OTHER_TENANT_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
USER_ID = "11111111-1111-4111-8111-111111111111"


class FakeResult:
    def __init__(self, data: List[Dict[str, Any]], count: Optional[int] = None):
        self.data = data
        self.count = count


class FakeQuery:
    def __init__(self, store: Dict[str, List[Dict[str, Any]]], table_name: str):
        self.store = store
        self.table_name = table_name
        self._operation = "select"
        self._payload: Optional[Dict[str, Any]] = None
        self._filters = []
        self._order_keys: List[tuple[str, bool]] = []
        self._limit: Optional[int] = None

    def select(self, *columns: str, count: Optional[str] = None):
        self._operation = "select"
        return self

    def insert(self, payload: Dict[str, Any]):
        self._operation = "insert"
        self._payload = dict(payload)
        return self

    def update(self, payload: Dict[str, Any]):
        self._operation = "update"
        self._payload = dict(payload)
        return self

    def delete(self):
        self._operation = "delete"
        return self

    def eq(self, key: str, value: Any):
        self._filters.append(("eq", key, value))
        return self

    def in_(self, key: str, values: List[Any]):
        self._filters.append(("in", key, list(values)))
        return self

    def neq(self, key: str, value: Any):
        self._filters.append(("neq", key, value))
        return self

    def order(self, key: str, desc: bool = False):
        self._order_keys.append((key, desc))
        return self

    def limit(self, count: int):
        self._limit = count
        return self

    def _matches(self, row: Dict[str, Any]) -> bool:
        for op, key, value in self._filters:
            if op == "eq" and row.get(key) != value:
                return False
            if op == "in" and row.get(key) not in value:
                return False
            if op == "neq" and row.get(key) == value:
                return False
        return True

    def execute(self) -> FakeResult:
        table = self.store.setdefault(self.table_name, [])

        if self._operation == "insert":
            row = dict(self._payload or {})
            row.setdefault("id", str(uuid.uuid4()))
            now = datetime.now(timezone.utc).isoformat()
            row.setdefault("created_at", now)
            if self.table_name != "configuration_revisions":
                row.setdefault("updated_at", now)
            if self.table_name == "configurations":
                row.setdefault("current_revision_id", None)
                row.setdefault("status", "draft")
                row.setdefault("draft_definition", {})
                row.setdefault("code", None)
                row.setdefault("description", None)
            if self.table_name == "projects":
                row.setdefault("is_default", False)
                row.setdefault("description", None)
            table.append(row)
            return FakeResult([dict(row)])

        if self._operation == "update":
            if self.table_name == "configuration_revisions":
                raise RuntimeError("immutable: configuration_revisions 不可 UPDATE")
            updated = []
            for row in table:
                if self._matches(row):
                    row.update(self._payload or {})
                    updated.append(dict(row))
            return FakeResult(updated)

        if self._operation == "delete":
            removed = [row for row in table if self._matches(row)]
            self.store[self.table_name] = [row for row in table if not self._matches(row)]
            return FakeResult(removed)

        rows = [dict(row) for row in table if self._matches(row)]
        for key, desc in reversed(self._order_keys):
            rows.sort(key=lambda r: r.get(key), reverse=desc)
        if self._limit is not None:
            rows = rows[: self._limit]
        return FakeResult(rows, count=len(rows))


class FakePostgrestClient:
    def __init__(self):
        self.tables: Dict[str, List[Dict[str, Any]]] = {}

    def table(self, name: str) -> FakeQuery:
        return FakeQuery(self.tables, name)


@pytest.fixture
def service():
    instance = ConfigurationService()
    fake = FakePostgrestClient()
    original_client = instance._client
    instance._client = fake
    yield instance, fake
    instance._client = original_client


def _create(name="测试配置", tenant_id=TENANT_ID, **overrides):
    definition = overrides.pop("definition", {})
    if overrides.get("type", "classify") == "classify" and definition is not None:
        # 发布分类配置需要类别清单；显式传 None 得到空草稿
        definition = {"classify": {"categories": ["invoice"]}, **definition}
    payload = {
        "tenant_id": tenant_id,
        "name": name,
        "type": "classify",
        "definition": definition,
    }
    payload.update(overrides)
    return payload


class TestCreateConfiguration:
    @pytest.mark.asyncio
    async def test_create_draft_has_no_revision(self, service):
        svc, fake = service
        created = await svc.create_configuration(_create())

        assert created["status"] == "draft"
        assert created["current_revision_id"] is None
        assert created["draft_definition"]["fields"] == []
        assert created["draft_definition"]["parse"]["backend"] == "mineru-task-api"
        assert fake.tables.get("configuration_revisions", []) == []

    @pytest.mark.asyncio
    async def test_create_uses_default_project_and_reuses_it(self, service):
        svc, fake = service
        first = await svc.create_configuration(_create(name="A"))
        second = await svc.create_configuration(_create(name="B"))

        projects = fake.tables["projects"]
        assert len(projects) == 1
        assert projects[0]["is_default"] is True
        assert first["project_id"] == second["project_id"] == projects[0]["id"]

    @pytest.mark.asyncio
    async def test_create_with_project_from_other_tenant_rejected(self, service):
        svc, fake = service
        fake.tables["projects"] = [{
            "id": "p-other",
            "tenant_id": OTHER_TENANT_ID,
            "name": "别的项目",
            "is_default": True,
        }]
        with pytest.raises(ConfigurationStateError):
            await svc.create_configuration(_create(project_id="p-other"))

    @pytest.mark.asyncio
    async def test_create_normalizes_definition_fields(self, service):
        svc, _ = service
        created = await svc.create_configuration(_create(
            definition={
                "fields": [{"field_key": "sample_name", "field_label": "样品名称"}],
                "extraction_prompt": "抽取字段",
                "parse": {"model_version": "vlm"},
            },
        ))

        definition = created["draft_definition"]
        assert definition["extraction_prompt"] == "抽取字段"
        assert definition["parse"]["model_version"] == "vlm"
        assert definition["parse"]["backend"] == "mineru-task-api"
        assert definition["fields"][0]["field_type"] == "text"
        assert definition["fields"][0]["sort_order"] == 0


class TestPublishLifecycle:
    @pytest.mark.asyncio
    async def test_publish_creates_immutable_revision_and_pointer(self, service):
        svc, fake = service
        created = await svc.create_configuration(_create(definition={"extraction_prompt": "v1"}))

        result = await svc.publish_configuration(created["id"], created_by=USER_ID)

        configuration = result["configuration"]
        revision = result["revision"]
        assert configuration["status"] == "published"
        assert configuration["current_revision_id"] == revision["id"]
        assert revision["revision_number"] == 1
        assert revision["definition"]["extraction_prompt"] == "v1"
        assert revision["published_at"] is not None
        assert len(fake.tables["configuration_revisions"]) == 1

    @pytest.mark.asyncio
    async def test_publish_published_without_changes_rejected(self, service):
        svc, _ = service
        created = await svc.create_configuration(_create())
        await svc.publish_configuration(created["id"])

        with pytest.raises(ConfigurationStateError):
            await svc.publish_configuration(created["id"])

    @pytest.mark.asyncio
    async def test_publish_classify_type_is_supported(self, service):
        svc, _ = service
        created = await svc.create_configuration(_create(
            type="classify",
            definition={"classify": {"categories": ["invoice"]}},
        ))

        published = await svc.publish_configuration(created["id"])

        assert published["revision"]["definition"]["classify"] == {
            "categories": [{"name": "invoice", "description": None}],
            "instructions": None, "max_pages": None,
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", ["classify", "split"])
    async def test_sorting_drafts_may_be_empty_but_publishing_needs_categories(self, service, kind):
        svc, _ = service
        created = await svc.create_configuration(_create(type=kind, definition=None))
        assert created["draft_definition"][kind]["categories"] == []

        with pytest.raises(ConfigurationValidationError, match="至少需要一个类别"):
            await svc.publish_configuration(created["id"])

    @pytest.mark.asyncio
    async def test_sorting_rules_are_validated_on_every_write(self, service):
        svc, _ = service
        with pytest.raises(ConfigurationValidationError, match="不认识的字段"):
            await svc.create_configuration(_create(
                type="classify", definition={"classify": {"fallback_label": "other"}}))
        created = await svc.create_configuration(_create(type="split", definition=None))
        with pytest.raises(ConfigurationValidationError, match="重复"):
            await svc.update_configuration(created["id"], {
                "definition": {"split": {"categories": ["A", "a"]}}})

    @pytest.mark.asyncio
    async def test_review_rules_are_normalized_from_draft_to_revision(self, service):
        svc, _ = service
        created = await svc.create_configuration(_create(type="review", definition=None))
        assert created["draft_definition"]["review"] == {
            "checks": [], "instructions": None, "document_labels": []}
        with pytest.raises(ConfigurationValidationError, match="至少需要一个审核点"):
            await svc.publish_configuration(created["id"])
        with pytest.raises(ConfigurationValidationError, match="重复"):
            await svc.update_configuration(created["id"], {"definition": {"review": {"checks": ["A", "a"]}}})

        await svc.update_configuration(created["id"], {
            "definition": {"review": {"checks": ["签字"], "document_labels": ["合同"]}}})
        published = await svc.publish_configuration(created["id"])

        assert published["revision"]["definition"]["review"] == {
            "checks": [{"name": "签字", "requirement": None, "severity": "medium"}],
            "instructions": None, "document_labels": ["合同"],
        }

    @pytest.mark.asyncio
    async def test_update_published_creates_new_draft_then_new_revision(self, service):
        svc, _ = service
        created = await svc.create_configuration(_create(definition={"extraction_prompt": "v1"}))
        first = await svc.publish_configuration(created["id"])
        first_revision = first["revision"]

        updated = await svc.update_configuration(created["id"], {
            "definition": {"extraction_prompt": "v2"},
        })
        assert updated["status"] == "draft"
        assert updated["current_revision_id"] == first_revision["id"]
        assert updated["draft_definition"]["extraction_prompt"] == "v2"
        assert len(await svc.list_revisions(created["id"])) == 1

        second = await svc.publish_configuration(created["id"])
        assert second["revision"]["revision_number"] == 2
        assert second["revision"]["definition"]["extraction_prompt"] == "v2"

        revisions = await svc.list_revisions(created["id"])
        assert [r["revision_number"] for r in revisions] == [2, 1]
        old = await svc.get_revision(first_revision["id"])
        assert old["definition"]["extraction_prompt"] == "v1"

    @pytest.mark.asyncio
    async def test_update_draft_does_not_create_revision(self, service):
        svc, _ = service
        created = await svc.create_configuration(_create())
        updated = await svc.update_configuration(created["id"], {
            "name": "改名",
            "definition": {"per_page_extraction": True},
        })

        assert updated["status"] == "draft"
        assert updated["name"] == "改名"
        assert updated["draft_definition"]["per_page_extraction"] is True
        assert await svc.list_revisions(created["id"]) == []

    @pytest.mark.asyncio
    async def test_definition_merge_keeps_untouched_sections(self, service):
        svc, _ = service
        created = await svc.create_configuration(_create(
            definition={
                "fields": [{"field_key": "a", "field_label": "A", "sort_order": 1}],
                "parse": {"model_version": "pipeline", "method": "auto"},
            },
        ))
        updated = await svc.update_configuration(created["id"], {
            "definition": {"parse": {"method": "ocr"}, "extraction_prompt": "抽取字段"},
        })

        definition = updated["draft_definition"]
        assert definition["fields"][0]["field_key"] == "a"
        assert definition["parse"]["model_version"] == "pipeline"
        assert definition["parse"]["method"] == "ocr"
        assert definition["extraction_prompt"] == "抽取字段"


class TestArchive:
    @pytest.mark.asyncio
    async def test_archive_published_blocks_update_and_publish(self, service):
        svc, _ = service
        created = await svc.create_configuration(_create())
        await svc.publish_configuration(created["id"])

        archived = await svc.archive_configuration(created["id"])
        assert archived["status"] == "archived"

        with pytest.raises(ConfigurationStateError):
            await svc.update_configuration(created["id"], {"name": "x"})
        with pytest.raises(ConfigurationStateError):
            await svc.publish_configuration(created["id"])

        again = await svc.archive_configuration(created["id"])
        assert again["status"] == "archived"

    @pytest.mark.asyncio
    async def test_archived_revision_still_readable(self, service):
        svc, _ = service
        created = await svc.create_configuration(_create(definition={"extraction_prompt": "keep"}))
        published = await svc.publish_configuration(created["id"])
        await svc.archive_configuration(created["id"])

        revision = await svc.get_revision(published["revision"]["id"])
        assert revision["definition"]["extraction_prompt"] == "keep"


class TestTenantScoping:
    @pytest.mark.asyncio
    async def test_list_filters_by_tenant(self, service):
        svc, _ = service
        await svc.create_configuration(_create(name="本租户", tenant_id=TENANT_ID))
        await svc.create_configuration(_create(name="别租户", tenant_id=OTHER_TENANT_ID))

        rows = await svc.list_configurations(tenant_id=TENANT_ID)
        assert [r["name"] for r in rows] == ["本租户"]

    @pytest.mark.asyncio
    async def test_list_flattens_current_revision_number(self, service):
        svc, fake = service
        await svc.create_configuration(_create(name="已发布"))
        await svc.create_configuration(_create(name="草稿"))
        for row in fake.tables["configurations"]:
            row["current"] = {"revision_number": 3} if row["name"] == "已发布" else None

        rows = await svc.list_configurations(tenant_id=TENANT_ID)
        assert {r["name"]: r["current_revision_number"] for r in rows} == {"已发布": 3, "草稿": None}
        assert all("current" not in r for r in rows)

    @pytest.mark.asyncio
    async def test_list_filters_by_status_and_type(self, service):
        svc, _ = service
        draft = await svc.create_configuration(_create(name="draft", type="classify"))
        published = await svc.create_configuration(_create(name="published", type="classify"))
        await svc.publish_configuration(published["id"])

        drafts = await svc.list_configurations(tenant_id=TENANT_ID, status="draft")
        assert [r["id"] for r in drafts] == [draft["id"]]

        classifies = await svc.list_configurations(tenant_id=TENANT_ID, type="classify")
        assert len(classifies) == 2


class TestDefinitionHelpers:
    def test_merge_definition_replaces_field_list(self):
        merged = merge_definition(
            {"fields": [{"field_key": "a", "field_label": "A"}], "extraction_mode": "vlm"},
            {"fields": [{"field_key": "b", "field_label": "B"}]},
        )
        assert [f["field_key"] for f in merged["fields"]] == ["b"]
        assert merged["extraction_mode"] == "vlm"

    def test_normalize_definition_preserves_unknown_keys(self):
        definition = normalize_definition({"custom_param": {"level": 2}})
        assert definition["custom_param"] == {"level": 2}
        assert "examples" not in definition

    def test_normalize_definition_drops_legacy_examples(self):
        definition = normalize_definition(
            {"examples": [{"example_input": "输入", "example_output": {"a": 1}}]}
        )
        assert "examples" not in definition

    def test_normalize_definition_drops_legacy_cleaner_module(self):
        definition = normalize_definition({"cleaner_module": "legacy.cleaner"})
        assert "cleaner_module" not in definition

    def test_merge_definition_ignores_legacy_dead_keys(self):
        merged = merge_definition(
            {},
            {
                "cleaner_module": "legacy.cleaner",
                "examples": [{"example_input": "输入", "example_output": {"a": 1}}],
            },
        )
        assert "cleaner_module" not in merged
        assert "examples" not in merged


class TestExtractionConfig:
    @staticmethod
    def definition(description="v1"):
        # ADR-0015：root_instruction 是整体抽取说明的唯一写入源，发布时烘焙为
        # data_schema.description；这里保留 authored description 以验证烘焙覆盖。
        return {"target": "per_doc", "root_instruction": description, "data_schema": {
            "type": "object", "properties": {"sample_name": {"type": "string"}},
            "description": "authoring-stage-stale", "additionalProperties": False,
        }, "ui": {"/properties/sample_name": {"label": "样品名称", "order": 0}}}

    def test_build_extraction_config_has_only_canonical_contract(self):
        definition = self.definition()
        config = build_extraction_config({"id": "c", "type": "extract",
            "current_revision_id": "r", "draft_definition": definition})
        assert config["data_schema"] == definition["data_schema"]
        assert config["revision_id"] == "r"
        assert "fields" not in config and "extraction_prompt" not in config
        assert "parse" not in config

    @pytest.mark.asyncio
    async def test_new_empty_draft_has_explicit_schema(self, service):
        svc, _ = service
        created = await svc.create_configuration(_create(type="extract"))
        assert set(created["draft_definition"]) == {
            "target", "data_schema", "ui", "extraction_strategy"
        }
        assert created["draft_definition"]["extraction_strategy"] == "full_document"
        assert created["draft_definition"]["data_schema"]["properties"] == {}

    @pytest.mark.asyncio
    async def test_revision_and_draft_do_not_share_mutable_contract(self, service):
        svc, _ = service
        created = await svc.create_configuration(_create(type="extract", definition=self.definition()))
        first = await svc.publish_configuration(created["id"])
        await svc.update_configuration(created["id"], {"definition": self.definition("v2")})
        before_publish = await svc.resolve_extraction_configuration(TENANT_ID, created["id"])
        assert before_publish["data_schema"]["description"] == "v1"
        assert before_publish["root_instruction"] == "v1"
        second = await svc.publish_configuration(created["id"])
        old = await svc.get_revision(first["revision"]["id"])
        new = await svc.get_revision(second["revision"]["id"])
        assert old["definition"]["data_schema"]["description"] == "v1"
        assert new["definition"]["data_schema"]["description"] == "v2"
        assert old["id"] == first["revision"]["id"]

    @pytest.mark.asyncio
    async def test_publish_requires_root_instruction(self, service):
        svc, fake = service
        definition = self.definition()
        definition.pop("root_instruction")
        created = await svc.create_configuration(_create(type="extract", definition=definition))
        with pytest.raises(ConfigurationStateError):
            await svc.publish_configuration(created["id"])
        assert not fake.tables.get("configuration_revisions")

    @pytest.mark.asyncio
    async def test_publish_bakes_root_instruction_over_authored_description(self, service):
        """root_instruction 是唯一源：发布时覆盖式烘焙，authored description 被替换。"""
        svc, _ = service
        created = await svc.create_configuration(
            _create(type="extract", definition=self.definition("发布版总纲"))
        )
        published = await svc.publish_configuration(created["id"])
        definition = published["revision"]["definition"]
        assert definition["data_schema"]["description"] == "发布版总纲"
        assert definition["root_instruction"] == "发布版总纲"

    @pytest.mark.asyncio
    async def test_resolve_id_code_name_respects_tenant(self, service):
        svc, _ = service
        created = await svc.create_configuration(_create(name="检测报告", code="inspection_report",
            type="extract", definition=self.definition()))
        await svc.publish_configuration(created["id"])
        for key in (created["id"], "inspection_report", "检测报告"):
            result = await svc.resolve_extraction_configuration(TENANT_ID, key)
            assert result["id"] == created["id"]
        assert await svc.resolve_extraction_configuration(OTHER_TENANT_ID, created["id"]) is None

    @pytest.mark.asyncio
    async def test_invalid_schema_rejected_before_config_insert(self, service):
        svc, fake = service
        with pytest.raises(ConfigurationStateError):
            await svc.create_configuration(_create(type="extract", definition={"data_schema": {"anyOf": []}}))
        assert not fake.tables.get("configurations")

    @pytest.mark.asyncio
    async def test_old_fields_are_not_converted(self, service):
        svc, fake = service
        with pytest.raises(ConfigurationStateError):
            await svc.create_configuration(_create(type="extract", definition={"fields": [{"field_key": "old"}]}))
        assert not fake.tables.get("configurations")

    @pytest.mark.asyncio
    async def test_publish_checks_stored_definition_again(self, service):
        svc, fake = service
        created = await svc.create_configuration(_create(type="extract", definition=self.definition()))
        fake.tables["configurations"][0]["draft_definition"] = {"fields": []}
        with pytest.raises(ConfigurationStateError):
            await svc.publish_configuration(created["id"])
        assert not fake.tables.get("configuration_revisions")
