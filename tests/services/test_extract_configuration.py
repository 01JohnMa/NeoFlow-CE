"""Authoring-only regression tests; no database/LLM calls."""
import copy
import json
from pathlib import Path

import pytest

from services.extract_configuration import (
    ExtractConfigurationError,
    draft_fields_definition,
    empty_extract_definition,
    merge_extract_definition,
    validate_extract_definition,
)
from services.extract_schema import validate_value

ROOT = Path(__file__).resolve().parents[2]


def test_empty_new_draft_is_explicit_schema():
    value = empty_extract_definition()
    assert set(value) == {'target', 'data_schema', 'ui', 'extraction_strategy'}
    assert validate_extract_definition(value) == value
    assert value['data_schema']['properties'] == {}
    assert value['extraction_strategy'] == 'full_document'


@pytest.mark.parametrize('definition', [None, [], {}, {'fields': []}, {'data_schema': None},
    {'data_schema': {'type': 'object'}, 'fields': []},
    {'data_schema': {'type': 'object'}, 'extraction_prompt': 'ignored?'}])
def test_invalid_or_legacy_definition_is_rejected(definition):
    with pytest.raises(ExtractConfigurationError):
        validate_extract_definition(definition)


@pytest.mark.parametrize('target', [None, '', False, 'per_table_row'])
def test_explicit_invalid_target_is_not_defaulted(target):
    with pytest.raises(ExtractConfigurationError):
        validate_extract_definition({**empty_extract_definition(), 'target': target})


@pytest.mark.parametrize('strategy', [None, '', False, 'unknown'])
def test_explicit_invalid_extraction_strategy_is_not_defaulted(strategy):
    with pytest.raises(ExtractConfigurationError):
        validate_extract_definition({**empty_extract_definition(), 'extraction_strategy': strategy})


def test_page_routed_strategy_is_retired():
    with pytest.raises(ExtractConfigurationError):
        validate_extract_definition({
            **empty_extract_definition(),
            'extraction_strategy': 'page_routed',
        })


def test_source_page_routed_is_valid_only_for_per_doc():
    definition = {**empty_extract_definition(), 'extraction_strategy': 'source_page_routed'}
    assert validate_extract_definition(definition) == definition
    with pytest.raises(ExtractConfigurationError, match='per_doc'):
        validate_extract_definition({**definition, 'target': 'per_page'})


def test_agentic_source_page_routed_is_valid_only_for_per_doc():
    definition = {**empty_extract_definition(), 'extraction_strategy': 'agentic_source_page_routed'}
    assert validate_extract_definition(definition) == definition
    with pytest.raises(ExtractConfigurationError, match='per_doc'):
        validate_extract_definition({**definition, 'target': 'per_page'})


def test_raw_execution_subset_is_not_narrowed_to_builder_profile():
    definition = {'data_schema': {'type': 'object', 'properties': {
        'n': {'type': 'integer', 'enum': [1, 2]},
        'value': {'type': ['string', 'null']},
        'nested': {'type': 'object', 'properties': {'list': {'type': 'array', 'items': {'type': 'boolean'}}}},
    }}}
    result = validate_extract_definition(definition)
    assert result == definition and result is not definition
    assert 'target' not in result


def test_ui_json_pointer_escaping_and_distinct_nested_keys():
    definition = empty_extract_definition()
    definition['data_schema']['properties'] = {
        'name': {'type': 'string'},
        'a/~b': {'type': 'array', 'items': {'type': 'object', 'properties': {'name': {'type': 'string'}}}},
    }
    definition['ui'] = {'/properties/name': {'label': '顶层'},
        '/properties/a~1~0b/items/properties/name': {'label': '子字段', 'order': 0}}
    assert validate_extract_definition(definition) == definition
    definition['ui']['/properties/a/~b/name'] = {'label': 'bad'}
    with pytest.raises(ExtractConfigurationError):
        validate_extract_definition(definition)


@pytest.mark.parametrize('metadata', [{'label': None}, {'order': -1}, {'order': True}, {'required': True}])
def test_ui_cannot_change_extraction_semantics(metadata):
    definition = empty_extract_definition()
    definition['data_schema']['properties']['name'] = {'type': 'string'}
    definition['ui'] = {'/properties/name': metadata}
    with pytest.raises(ExtractConfigurationError):
        validate_extract_definition(definition)


def test_ui_aliases_accept_normalized_unique_names_and_allow_duplicate_sibling_labels():
    definition = empty_extract_definition()
    definition['data_schema']['properties'] = {
        'nmpa_acceptance_no': {'type': 'string'},
        'name': {'type': 'string'},
        'other': {'type': 'string'},
        'parent': {'type': 'object', 'properties': {'child': {'type': 'string'}}},
    }
    definition['ui'] = {
        '/properties/nmpa_acceptance_no': {'label': 'NMPA受理号', 'order': 3,
                                           'aliases': ['受理号', 'NMPA Number']},
        '/properties/name': {'label': '项目名称', 'aliases': ['试验简称']},
        '/properties/other': {'label': '项目名称'},
        '/properties/parent': {'label': '名称'},
        '/properties/parent/properties/child': {'label': '子项', 'aliases': ['名称']},
    }
    assert validate_extract_definition(definition) == definition


@pytest.mark.parametrize('metadata,message', [
    ({'label': '项目名称', 'aliases': []}, r'aliases 必须是非空'),
    ({'label': '项目名称', 'aliases': '受理号'}, r'aliases 必须是非空'),
    ({'label': '项目名称', 'aliases': ['受理号', 1]}, r'aliases 每项必须是字符串'),
    ({'label': '项目名称', 'aliases': [' ']}, r'aliases 每项归一化后不能为空'),
    ({'label': '项目名称', 'aliases': ['——']}, r'aliases 每项归一化后不能为空'),
    ({'label': '项目名称', 'aliases': ['受理号', '受 理 号']}, r'aliases 归一化后不能重复'),
    ({'label': '项目名称', 'aliases': ['项目 名称：']}, r'aliases 不能与本字段 label 相同'),
])
def test_ui_aliases_with_invalid_shape_or_self_conflict_are_rejected(metadata, message):
    definition = empty_extract_definition()
    definition['data_schema']['properties'] = {'name': {'type': 'string'}}
    definition['ui'] = {'/properties/name': metadata}
    with pytest.raises(ExtractConfigurationError, match=message) as exc:
        validate_extract_definition(definition)
    assert 'ui[/properties/name].aliases' in str(exc.value)


@pytest.mark.parametrize('other_metadata,alias', [
    ({'label': '项目名称'}, '项目名称：'),
    ({'label': '名称', 'aliases': ['试验简称']}, '试 验 简 称'),
])
def test_ui_alias_conflicts_with_sibling_label_or_alias(other_metadata, alias):
    definition = empty_extract_definition()
    definition['data_schema']['properties'] = {'a': {'type': 'string'}, 'b': {'type': 'string'}}
    definition['ui'] = {
        '/properties/a': {'label': '受理号', 'aliases': [alias]},
        '/properties/b': other_metadata,
    }
    with pytest.raises(ExtractConfigurationError, match=r'ui\[/properties/a\]\.aliases .*同层'):
        validate_extract_definition(definition)


def test_schema_replacement_is_not_recursive_merge_and_rejects_stale_ui():
    base = draft_fields_definition([{'field_key': 'old', 'field_type': 'text'}])
    new_schema = {'type': 'object', 'properties': {'new': {'type': 'string'}}}
    with pytest.raises(ExtractConfigurationError):
        merge_extract_definition(base, {'data_schema': new_schema})
    merged = merge_extract_definition(base, {'data_schema': new_schema, 'ui': {}})
    assert 'old' not in merged['data_schema']['properties']
    assert 'old' in base['data_schema']['properties']


def test_ai_proposal_materializes_once_without_persisted_fields_or_example_values():
    fields = [{'field_key': 'date', 'field_label': '日期', 'field_type': 'date', 'sample_value': 'private'}]
    result = draft_fields_definition(fields, '全局规则')
    assert set(result) == {'target', 'data_schema', 'ui', 'extraction_strategy', 'root_instruction'}
    assert result['root_instruction'] == '全局规则'
    assert 'description' not in result['data_schema']
    assert 'private' not in json.dumps(result)
    assert 'required' not in result['data_schema']
    assert result['data_schema']['properties']['date']['format'] == 'date'


def test_root_instruction_type_validated_and_publish_gate_is_separate():
    """authoring 层只校验 root_instruction 的类型；非空强制留给发布期（ADR-0015）。"""
    definition = validate_extract_definition(
        {**empty_extract_definition(), 'root_instruction': '说明'}
    )
    assert definition['root_instruction'] == '说明'
    with pytest.raises(ExtractConfigurationError):
        validate_extract_definition({**empty_extract_definition(), 'root_instruction': 123})
    with pytest.raises(ExtractConfigurationError):
        validate_extract_definition({**empty_extract_definition(), 'scene': 'x'})


def test_ai_duplicate_keys_rejected_before_map_overwrite():
    with pytest.raises(ExtractConfigurationError, match='重复'):
        draft_fields_definition([{'field_key': 'a', 'field_type': 'text'}, {'field_key': 'a', 'field_type': 'number'}])

