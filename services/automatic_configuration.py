"""Trusted admission adapter for first-request configuration skeleton registration."""
from services.caller_contract import prepare_contract
from services.approved_field_matching import resolve_approved
from services.extract_provenance import fingerprint
from services.configuration_service import configuration_service
from services.supabase_service import supabase_service


async def register_caller_configuration(tenant_id, user_id, fields, *, root_instruction=None, document_kind=None):
    if not tenant_id:
        raise ValueError('Trusted tenant context required')
    contract = prepare_contract(fields, root_instruction=root_instruction, document_kind=document_kind)
    result = await configuration_service._run_sync(lambda: supabase_service.client.rpc(
        'register_caller_configuration', {
            'p_tenant':tenant_id, 'p_actor':user_id,
            'p_contract_hash':contract['caller_contract_hash'],
            'p_definition':{**contract['definition'], 'root_instruction':contract['definition']['data_schema']['description']},
            'p_contract':{k:v for k,v in contract.items() if k != 'definition'},
        }).execute())
    rows = result.data or []
    row = rows if isinstance(rows, dict) else rows[0] if rows else None
    if not row:
        raise RuntimeError('Automatic configuration registration returned no snapshot')
    catalog=await load_approved_catalog(tenant_id,row['configuration_id'])
    properties,audit=resolve_approved(contract['fields'],contract['definition']['data_schema']['properties'],
        root_instruction=contract['definition']['data_schema']['description'],document_kind=contract['trusted_document_kind'],catalog=catalog)
    contract['definition']['data_schema']['properties']=properties
    contract['matching_audit']=audit
    contract['rule_baseline']=fingerprint({'catalog':catalog,'root_version':contract['root_instruction_version'],'root_sha256':contract['root_instruction_sha256']})
    return row, contract


def _ui_labels(fields, prefix='/properties/'):
    """记下每个字段的名称，之后同名模板的调用按它核对名称（ADR-0032）。"""
    ui = {}
    for order, field in enumerate(fields):
        path = prefix + field['key'].replace('~', '~0').replace('/', '~1')
        ui[path] = {'label': field.get('label') or field['key'], 'order': order}
        if field.get('itemFields'):
            infix = '/properties/' if field['type'] == 'object' else '/items/properties/'
            ui.update(_ui_labels(field['itemFields'], path + infix))
    return ui


async def register_named_configuration(tenant_id, user_id, code, fields, *, root_instruction=None, document_kind=None):
    """以调用方传的模板编码登记新模板；编码已存在时原样返回已有配置（created=false），不改它。"""
    if not tenant_id:
        raise ValueError('Trusted tenant context required')
    contract = prepare_contract(fields, root_instruction=root_instruction, document_kind=document_kind)
    definition = {**contract['definition'], 'root_instruction': contract['definition']['data_schema']['description'],
                  'ui': _ui_labels(contract['fields'])}
    result = await configuration_service._run_sync(lambda: supabase_service.client.rpc(
        'register_named_caller_configuration', {
            'p_tenant': tenant_id, 'p_actor': user_id, 'p_code': code, 'p_definition': definition,
        }).execute())
    rows = result.data or []
    row = rows if isinstance(rows, dict) else rows[0] if rows else None
    if not row:
        raise RuntimeError('Named configuration registration returned no snapshot')
    return row, contract


async def record_template_field_library(tenant_id, configuration_id, job_id, rows):
    """新字段与写法不同的字段记入模板字段库；返回写入行数。"""
    if not rows:
        return 0
    result = await configuration_service._run_sync(lambda: supabase_service.client.rpc(
        'record_template_field_library', {
            'p_tenant': tenant_id, 'p_configuration': configuration_id, 'p_job': job_id, 'p_rows': rows,
        }).execute())
    return result.data


async def load_approved_catalog(tenant_id,configuration_id):
    response=await configuration_service._run_sync(lambda:supabase_service.client.rpc('get_approved_field_catalog',{'p_tenant':tenant_id,'p_configuration':configuration_id}).execute())
    return response.data or {'entries':[]}


async def load_registered_contract(tenant_id,configuration_id):
    response=await configuration_service._run_sync(lambda:supabase_service.client.rpc('get_caller_configuration_contract',{'p_tenant':tenant_id,'p_configuration':configuration_id}).execute())
    return response.data
