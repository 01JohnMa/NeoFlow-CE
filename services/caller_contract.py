"""Canonical minimal caller input. Pure boundary; no registry/LLM/database side effects."""
import copy
import json
from services.caller_field_set import CallerFieldSetError, compile_caller_field_set
from services.extract_provenance import fingerprint

VERSION = 'caller-contract-v1'
DEFAULT_ROOT_VERSION = 'caller-root-v1'
DEFAULT_ROOT = ('仅依据所提交文档抽取指定字段；无依据时返回 null，不推断未提供的业务约定。'
                '忠实保留原文数字与单位含义，以及否定、条件和例外；文本字段不要擅自概括删减。'
                '遵循字段结构，number 字段只输出数值，不把单位附加到数值中；字段名不明确时不得编造含义。')


def normalize_fields(fields):
    if not isinstance(fields, list) or not fields:
        raise CallerFieldSetError('fields 必须是非空数组')
    normalized = []
    seen = set()
    for index, raw in enumerate(fields):
        if isinstance(raw, str):
            item = {'key': raw, 'label': raw, 'type': 'string'}
        elif isinstance(raw, dict):
            item = copy.deepcopy(raw)
            if 'key' not in item:
                item['key'] = item.get('label')
            item.setdefault('type', 'string')
            if 'label' not in item and isinstance(item.get('key'), str):
                item['label'] = item['key']
        else:
            raise CallerFieldSetError(f'fields[{index}] 必须是字段名或字段对象')
        if not isinstance(item.get('type'), str):
            raise CallerFieldSetError(f'fields[{index}].type 必须是字符串')
        key = item.get('key')
        if not isinstance(key, str) or not key.strip() or key != key.strip():
            raise CallerFieldSetError(f'fields[{index}] 缺少有效字段名')
        if key in seen:
            raise CallerFieldSetError(f'字段重复: {key}')
        seen.add(key)
        if 'itemFields' in item:
            item['itemFields'] = normalize_fields(item['itemFields'])
        normalized.append(item)
    return normalized


def _identity_fields(fields):
    """Order is presentation; keys, labels, constraints and explicit semantics are identity."""
    result = []
    for entry in sorted(fields, key=lambda item: item['key']):
        item = copy.deepcopy(entry)
        if 'itemFields' in item:
            item['itemFields'] = _identity_fields(item['itemFields'])
        if isinstance(item.get('options'), list):
            item['options'] = sorted(set(item['options']))
        result.append(item)
    return result


def prepare_contract(fields, *, root_instruction=None, document_kind=None):
    """Caller optional document kind is a declared scope, not verified classifier output.

    Caller must never supply tenant identity through this object; the registry adapter
    obtains it from authenticated context. No configuration/revision is needed here.
    """
    if root_instruction is not None and (not isinstance(root_instruction, str) or not root_instruction.strip()):
        raise CallerFieldSetError('提供 root_instruction 时必须是非空字符串')
    if document_kind is not None and (not isinstance(document_kind, str) or not document_kind.strip()):
        raise CallerFieldSetError('提供 document_kind 时必须是非空字符串')
    fields = normalize_fields(fields)
    if any('standard_key' in field for field in fields):
        raise CallerFieldSetError('首次未选择已批准标准目录，不能指定 standard_key')
    root = root_instruction.strip() if root_instruction is not None else DEFAULT_ROOT
    declaration = {'fields': fields, 'field_resolution': {'mode': 'hybrid_v1', 'revision_id': 'contract-validation'}}
    compiled = compile_caller_field_set(json.dumps(declaration), root_instruction=root,
                published_revision={'id':'contract-validation','definition':{'data_schema':{'type':'object','properties':{}}}})
    compiled['data_schema'].pop('x-neoflow-field-resolution')
    declared_kind = document_kind.strip() if document_kind is not None else 'unknown'
    identity = {'version': VERSION, 'fields': _identity_fields(fields), 'root_instruction': root_instruction.strip() if root_instruction is not None else None,
                'declared_document_kind': declared_kind}
    return {'version': VERSION, 'fields': fields, 'definition': compiled, 'root_instruction': root,
            'root_instruction_version': DEFAULT_ROOT_VERSION if root_instruction is None else 'caller-authored-v1',
            'root_instruction_sha256': fingerprint(root),
            'caller_contract_hash': fingerprint(identity),
            'declared_document_kind': declared_kind, 'trusted_document_kind': 'unknown',
            'description_status': {entry['key']: 'caller_authored' if 'description' in entry else 'pending'
                                   for entry in fields}}
