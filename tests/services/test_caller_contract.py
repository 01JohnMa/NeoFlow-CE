import copy
import pytest
from services.caller_contract import prepare_contract
from services.caller_field_set import CallerFieldSetError


def test_only_fields_required_and_no_fabricated_descriptions():
    value=prepare_contract(['方案编号','入选标准'])
    assert list(value['definition']['data_schema']['properties'])==['方案编号','入选标准']
    assert all(n['type']=='string'for n in value['definition']['data_schema']['properties'].values())
    assert value['description_status']=={'方案编号':'pending','入选标准':'pending'}
    assert value['trusted_document_kind']=='unknown'
    assert value['definition']['data_schema']['properties']['方案编号']['description']=='方案编号'


def test_named_label_and_existing_object_forms():
    assert prepare_contract([{'label':'名称'}])['caller_contract_hash']==prepare_contract(['名称'])['caller_contract_hash']
    original=[{'key':'code','type':'string','label':'编号','description':'保留原文破折号'}]
    saved=copy.deepcopy(original);value=prepare_contract(original)
    assert original==saved and value['description_status']['code']=='caller_authored'
    assert value['definition']['data_schema']['properties']['code']['description']=='保留原文破折号'


def test_identity_is_order_stable_but_semantics_sensitive():
    fields=[{'key':'n','type':'number'}, {'key':'e','type':'enum','options':['B','A']}]
    first=prepare_contract(fields)['caller_contract_hash']
    reverse=copy.deepcopy(list(reversed(fields)));reverse[0]['options'].reverse()
    assert prepare_contract(reverse)['caller_contract_hash']==first
    for change in [{'description':'毫克'},{'label':'重量'},{'type':'string'}]:
        changed=copy.deepcopy(fields);changed[0].update(change)
        assert prepare_contract(changed)['caller_contract_hash']!=first
    assert prepare_contract(fields,document_kind='protocol')['caller_contract_hash']!=first
    assert prepare_contract(fields,root_instruction='以克输出')['caller_contract_hash']!=first


@pytest.mark.parametrize('fields',[[],None,[''],[' x'],['x','x'],[{}],[{'key':'x','type':'enum'}],[{'key':'x','type':'date'}],[{'key':'x','secret':'x'}]])
def test_bad_input_still_fails_closed(fields):
    with pytest.raises(CallerFieldSetError):prepare_contract(fields)


def test_explicit_rule_is_identity_and_never_auto_enabled():
    free=prepare_contract(['note'])
    ruled=prepare_contract([{'key':'note','rule_ref':{'id':'text.full_content','version':'1'}}])
    assert free['caller_contract_hash']!=ruled['caller_contract_hash']
    assert ruled['definition']['data_schema']['properties']['note']['x-neoflow-field-rule']['version']=='1'


def test_caller_cannot_assert_trusted_document_kind():
    value=prepare_contract(['x'],document_kind='protocol')
    assert value['declared_document_kind']=='protocol'
    assert value['trusted_document_kind']=='unknown'


def test_equivalent_root_whitespace_and_bad_type():
    assert prepare_contract(['x'],root_instruction=' 原文 ')['caller_contract_hash']==prepare_contract(['x'],root_instruction='原文')['caller_contract_hash']
    for value in ([],{},None):
        with pytest.raises(CallerFieldSetError):prepare_contract([{'key':'x','type':value}])


def test_platform_root_upgrade_does_not_create_new_template_identity(monkeypatch):
    from services import caller_contract as module
    first=module.prepare_contract(['x'])
    monkeypatch.setattr(module,'DEFAULT_ROOT',module.DEFAULT_ROOT+'平台下一版指导。')
    monkeypatch.setattr(module,'DEFAULT_ROOT_VERSION','caller-root-v2')
    second=module.prepare_contract(['x'])
    assert first['caller_contract_hash']==second['caller_contract_hash']
    assert first['root_instruction_sha256']!=second['root_instruction_sha256']
