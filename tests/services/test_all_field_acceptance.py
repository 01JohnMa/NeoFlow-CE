"""All-field boundary checks, not semantic model evaluation."""
import copy
import hashlib
import json
from pathlib import Path
import pytest
from services.caller_contract import prepare_contract
from services.caller_field_set import CallerFieldSetError
from services.approved_field_matching import resolve_approved
from services.extract_provenance import fingerprint
from services.extract_schema import validate_value
from services.extract_prompt import build_extract_messages

ROOT=Path(__file__).resolve().parents[2]
SUITE=ROOT/'benchmarks/prj_basic_info_drug_registration/acceptance-v2-draft'
if not (SUITE/'input-contract.json').exists():
    pytest.skip('Local acceptance corpus not packaged for publication',allow_module_level=True)
from scripts.run_prj_basic_info_benchmark import DEFAULT_MANIFEST  # noqa: E402  社区版和内部版不带这个脚本，跳过之后才能导入

CONTRACT=json.loads((SUITE/'input-contract.json').read_text())
SEED=ROOT/'configurations/seeds/prj-basic-info-drug-registration.json'


def test_full_inventory_and_no_thirteen_whitelist():
    seed=json.loads(SEED.read_text())['definition']['data_schema']['properties']
    assert hashlib.sha256(SEED.read_bytes()).hexdigest()==CONTRACT['seed_sha256']
    rows=CONTRACT['standard_inventory']
    assert len(rows)==46 and {r['key']for r in rows}==set(seed)
    assert sum(r['meaning_change']=='confirmed_draft'for r in rows)==13
    assert sum(r['meaning_change']=='unchanged'for r in rows)==25
    assert sum(r['meaning_change']=='added'for r in rows)==6
    assert {r['key']for r in rows if r['meaning_change']=='reclassified'}=={'indication','human_resource_review'}
    for row in rows:assert row['schema']==seed[row['key']]
    minimal=prepare_contract([r['key']for r in rows]+['库外任意字段'])
    assert len(minimal['fields'])==47
    assert all(n['type']=='string'and 'enum'not in n for n in minimal['definition']['data_schema']['properties'].values())
    typed=prepare_contract(CONTRACT['fields'])
    assert len(typed['fields'])==46


def test_arbitrary_types_nested_arrays_and_unrestricted_free_values():
    fields=['protocol_version','自定义文本',{'key':'自定义数量','type':'number'},{'key':'自定义日期','type':'date','format':'yyyy-MM-dd'}, {'key':'自定义枚举','type':'enum','options':['调用方甲','调用方乙']},{'key':'自定义列表','type':'string[]'}, {'key':'自定义嵌套','type':'product[]','itemFields':[{'key':'剂量','type':'number'},{'key':'子列表','type':'product[]','itemFields':['备注']}]}]
    params=prepare_contract(fields);schema=params['definition']['data_schema']
    value={'protocol_version':'任意未注册版本','自定义文本':'不在任何标准枚举里','自定义数量':3.5,'自定义日期':'2027-02-03','自定义枚举':'调用方乙','自定义列表':['a','b'],'自定义嵌套':[{'剂量':2,'子列表':[{'备注':'本地合成'}]}]}
    assert not validate_value(schema,value)
    bad=copy.deepcopy(value);bad['自定义枚举']='未声明值'
    assert validate_value(schema,bad)
    msgs=build_extract_messages(schema=schema,target='per_doc',source_text='SYNTHETIC')
    assert '自定义嵌套'in msgs[1]['content'] and '子列表'in msgs[1]['content']


@pytest.mark.parametrize('field',[{'key':'e','type':'enum'},{'key':'d','type':'date'},{'key':'p','type':'product[]'}])
def test_explicit_complex_types_keep_necessary_shape_validation(field):
    with pytest.raises(CallerFieldSetError):prepare_contract([field])


def test_matcher_handles_all_seed_shapes_only_with_hypothetically_approved_scope():
    seed=json.loads(SEED.read_text())['definition']['data_schema']['properties'];fields=[{'key':k}for k in seed]
    catalog={'version':'synthetic-only','entries':[{'key':k,'version':'test','status':'approved','approved_aliases':[],'document_kind':'synthetic','root_sha256':fingerprint('same root'),'schema':n}for k,n in seed.items()]}
    out,audit=resolve_approved(fields,seed,root_instruction='same root',document_kind='synthetic',catalog=catalog)
    assert len(audit)==46 and all(a['status']=='matched'for a in audit.values()) and out==seed
    _,empty=resolve_approved(fields,seed,root_instruction='same root',document_kind='synthetic',catalog={})
    assert all(a['status']=='free'for a in empty.values())


@pytest.mark.skipif(not DEFAULT_MANIFEST.exists(),reason='真实方案的标准答案只在本机测试资料目录里（NEOFLOW_TEST_DOCS）')
def test_new_expectations_are_complete_inventory_but_do_not_fake_full_quality_gold():
    cases=sorted((DEFAULT_MANIFEST.parent/'acceptance-v2-draft').glob('*.json'));assert len(cases)==3
    for path in cases:
        case=json.loads(path.read_text())
        expected=case['field_expectations'];assert set(expected)=={r['key']for r in CONTRACT['standard_inventory']}
        legacy=DEFAULT_MANIFEST.parent/'gold'/path.name
        assert hashlib.sha256(legacy.read_bytes()).hexdigest()==case['legacy_gold_sha256']
        for key,row in expected.items():
            if row['status']=='source_backed_proposed_not_independently_validated':
                assert key=='protocol_version' and row['confirmed_policy_reference']
                a,b=row['evidence']['value_span'];assert row['evidence']['quote'][a:b]==row['expected']
            elif row['status']=='pending_source_review':assert 'expected'not in row
            elif row['status']=='legacy_expected_unmodified':assert row['expected']==row['legacy_value']


def test_scorer_is_the_one_the_policy_pins():
    policy=json.loads((SUITE/'scoring-policy.json').read_text())
    assert hashlib.sha256((ROOT/policy['original_scorer']).read_bytes()).hexdigest()==policy['original_scorer_sha256']
