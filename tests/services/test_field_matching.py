"""Hybrid admission inherits configuration semantics, never fuzzy matching."""
import copy
import json
import pytest
from services.caller_field_set import CallerFieldSetError, compile_caller_field_set
from services.extract_schema import check_schema, schema_hash
from services.field_matching import ANNOTATION
from services.extract_prompt import build_extract_messages


def revision():
    return {'id':'rev-1','definition':{'data_schema':{'type':'object','properties':{
        'name':{'type':'string','description':'原文中的正式名称，不输出简称'},
        'status':{'type':'string','enum':['A','B'],'description':'原文状态'},
    }},'ui':{'/properties/name':{'label':'名称'},'/properties/status':{'label':'状态'}}}}


def compile_fields(fields, *, rev=None, mode=True):
    payload={'fields':fields}
    if mode:payload['field_resolution']={'mode':'hybrid_v1','revision_id':'rev-1'}
    return compile_caller_field_set(json.dumps(payload),root_instruction='以原文为准',published_revision=rev or revision())['data_schema']


def field(key='name', **kw):return {'key':key,'type':'string',**kw}
def record(schema, key='name'):return schema[ANNOTATION]['fields']['/properties/'+key]


def test_partial_all_and_zero_matches_and_legacy():
    schema=compile_fields([field(),field('novel',label='新定义')])
    assert record(schema)['status']=='matched'
    assert record(schema,'novel')['reason']=='no_match'
    assert schema['properties']['name']['description']=='原文中的正式名称，不输出简称'
    assert schema['properties']['novel']['description']=='新定义'
    assert record(compile_fields([field()]))['status']=='matched'
    assert record(compile_fields([field('unknown')]),'unknown')['status']=='free'
    old=compile_fields([field()],mode=False)
    assert old=={'type':'object','description':'以原文为准','properties':{'name':{'type':'string','description':'name'}},'additionalProperties':False}
    assert not check_schema(schema)


@pytest.mark.parametrize('entry,source',[(field('renamed',label='名称'),'unique_alias'),(field('renamed',standard_key='name'),'explicit_key'),(field(label='名称'),'exact_key')])
def test_exact_alias_and_explicit_key(entry,source):
    schema=compile_fields([entry]);assert record(schema,entry['key'])['source']==source
    assert record(schema,entry['key'])['status']=='matched'
    assert list(schema['properties'])==[entry['key']]


@pytest.mark.parametrize('entry,reason',[
    (field(label='仅提取简称'),'label_conflict'),(field(description='仅提取简称'),'custom_description'),
    (field(resolution='free'),'explicit_free'),(field(rule_ref={'id':'text.full_content','version':'1'}),'explicit_rule'),
    (field('other',standard_key='missing'),'unknown_standard'),(field('name',type='number'),'shape_conflict'),
])
def test_safe_fallbacks(entry,reason):
    schema=compile_fields([entry]);assert record(schema,entry['key'])['reason']==reason
    if 'description'in entry:assert schema['properties'][entry['key']]['description']==entry['description']


def test_ambiguous_and_conflicting_aliases_never_hijack():
    rev=revision();rev['definition']['ui']['/properties/status']['label']='名称'
    assert record(compile_fields([field('renamed',label='名称')],rev=rev),'renamed')['reason']=='ambiguous_alias'
    assert record(compile_fields([field(label='状态')]))['reason']=='label_conflict'
    assert record(compile_fields([field('name',label='名称')],rev=rev))['reason']=='ambiguous_alias'


def test_enum_set_identity_preserves_caller_order():
    good=compile_fields([field('status',type='enum',options=['B','A'])]);assert record(good,'status')['status']=='matched'
    assert good['properties']['status']['enum']==['B','A']
    bad=compile_fields([field('status',type='enum',options=['A','C'])]);assert record(bad,'status')['reason']=='shape_conflict'


def test_nullable_does_not_change_shape_matching_in_hybrid_mode():
    schema=compile_fields([field(nullable=True)])
    assert record(schema)['status']=='matched'
    assert schema['properties']['name']['type']==['string','null']
    assert schema['properties']['name']['description']=='原文中的正式名称，不输出简称'


def test_frozen_snapshot_hash_and_model_projection():
    rev=revision();first=compile_fields([field()],rev=rev)
    rev['definition']['data_schema']['properties']['name']['description']='changed'
    second=compile_fields([field()],rev=rev)
    assert first['properties']['name']['description']!='changed'
    assert schema_hash(first)!=schema_hash(second)
    assert first[ANNOTATION]['catalog_sha256']!=second[ANNOTATION]['catalog_sha256']
    messages=build_extract_messages(schema=first,target='per_doc',source_text='虚构资料',unit_label='整份文档')
    assert ANNOTATION not in json.dumps(messages)
    assert not check_schema(first)


@pytest.mark.parametrize('selection',[None,{}, {'mode':'latest','revision_id':'rev-1'}, {'mode':'hybrid_v1','revision_id':'rev-2'}, {'mode':'hybrid_v1','revision_id':2}])
def test_bad_version_fails(selection):
    with pytest.raises(CallerFieldSetError):compile_caller_field_set(json.dumps({'fields':[field()],'field_resolution':selection}),root_instruction='原文',published_revision=revision())


def test_nested_shape_and_custom_description():
    entries=[{'key':'items','type':'product[]','itemFields':[field()]}]
    legacy=compile_fields(entries,mode=False)
    standard=copy.deepcopy(legacy['properties']['items']);standard['description']='产品列表'
    standard['items']['properties']['name']['description']='产品正式名称'
    rev={'id':'rev-1','definition':{'data_schema':{'type':'object','properties':{'items':standard}}}}
    schema=compile_fields(entries,rev=rev)
    assert record(schema,'items')['status']=='matched'
    assert schema['properties']['items']['items']['properties']['name']['description']=='产品正式名称'
    assert schema[ANNOTATION]['fields']['/properties/items/items/properties/name']['status']=='matched'
    entries[0]['itemFields'][0]['description']='仅简称'
    schema=compile_fields(entries,rev=rev)
    assert record(schema,'items')['reason']=='custom_description'
    assert schema['properties']['items']['items']['properties']['name']['description']=='仅简称'


def test_invalid_annotation_and_legacy_reject_new_entry_keys():
    schema=compile_fields([field()]);schema[ANNOTATION]['catalog_sha256']='bad';assert check_schema(schema)
    with pytest.raises(CallerFieldSetError):compile_fields([field(description='custom')],mode=False)


def test_required_membership_and_explicit_custom_label_fallback():
    rev=revision();rev['definition']['data_schema']['required']=['name']
    assert record(compile_fields([field()],rev=rev))['reason']=='shape_conflict'
    custom=field('Nickname',label='Nickname',standard_key='name')
    schema=compile_fields([custom])
    assert record(schema,'Nickname')['reason']=='label_conflict'
    assert schema['properties']['Nickname']['description']=='Nickname'


def test_nested_label_conflict_and_shape_named_description():
    entries=[{'key':'items','type':'product[]','itemFields':[field('description',label='简述')]}]
    standard=copy.deepcopy(compile_fields(entries,mode=False)['properties']['items'])
    standard['items']['properties']['description']['description']='正式完整说明'
    rev={'id':'rev-1','definition':{'data_schema':{'type':'object','properties':{'items':standard}}}}
    assert record(compile_fields(entries,rev=rev),'items')['reason']=='nested_label_conflict'
    entries[0]['itemFields'][0].pop('label')
    assert record(compile_fields(entries,rev=rev),'items')['status']=='matched'
    standard['items']['properties']['description']['type']='number'
    assert record(compile_fields(entries,rev=rev),'items')['reason']=='shape_conflict'


@pytest.mark.parametrize('attr,value',[('status',[]),('source',{}),('standard_key',[]),('reason',None)])
def test_untrusted_audit_is_rejected_without_exception(attr,value):
    from services.extract_configuration import validate_extract_definition, ExtractConfigurationError
    schema=compile_fields([field()]);record(schema)[attr]=value
    assert check_schema(schema)
    with pytest.raises(ExtractConfigurationError):
        validate_extract_definition({'target':'per_doc','data_schema':schema})
