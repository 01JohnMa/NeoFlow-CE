"""Draft integrity and admission isolation; no claim of semantic model quality."""
import hashlib
import json
from pathlib import Path
import pytest
from services.caller_contract import prepare_contract
from services.caller_field_set import CallerFieldSetError
from services.field_rules import RULES

ROOT=Path(__file__).resolve().parents[2]
PATH=ROOT/'configurations/field_rule_drafts/clinical-conservative-v1-draft.json'
DRAFT=json.loads(PATH.read_text())


def test_draft_content_is_fixed_version_and_cannot_claim_quality_or_execution():
    assert hashlib.sha256(PATH.read_bytes()).hexdigest()=="3c104cfe8351d36a441b83b38ecaef7b321f58fc0741dcd60cfdbdc9f57c3058"
    assert DRAFT['version']=='1-draft'
    assert DRAFT['business_confirmation']['scope']=='six_user_visible_summaries_only'
    assert not any(DRAFT['execution'].values())
    assert len(DRAFT['rules'])==13
    for rule in DRAFT['rules']:
        assert rule['quality_status']=='not_run' and rule['publication_status']=='draft'
        assert rule['business_meaning_confirmed'] is True
        body={k:rule[k]for k in ['id','version','field','instruction']}
        assert rule['content_sha256']==hashlib.sha256(json.dumps(body,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()


@pytest.mark.parametrize('rule',DRAFT['rules'],ids=lambda r:r['field'])
def test_confirmed_draft_is_not_an_executable_rule_reference(rule):
    assert (rule['id'],rule['version']) not in RULES
    with pytest.raises(CallerFieldSetError,match='未知字段规则'):
        prepare_contract([{'key':rule['field'],'rule_ref':{'id':rule['id'],'version':rule['version']}}])


def test_same_thirteen_bare_fields_preserve_exact_pre_draft_contract():
    expected=json.loads((ROOT/'tests/fixtures/confirmed_rule_drafts_baseline.json').read_text())
    actual=prepare_contract([r['field']for r in DRAFT['rules']])
    assert actual==expected
    assert all(v=='pending'for v in actual['description_status'].values())
    assert actual['trusted_document_kind']=='unknown'
    for field,node in actual['definition']['data_schema']['properties'].items():
        assert node['description']==field and 'x-neoflow-field-rule'not in node


def test_illustrations_are_not_recorded_model_results_or_gold():
    for rule in DRAFT['rules']:
        for example in rule['examples']:
            assert example['kind']=='synthetic_illustration_not_model_output'
            assert set(example)=={'source','expected','kind'}
