"""New matcher: exact approved applicability, no UI-label inference or NLP guessing."""
from copy import deepcopy
from services.extract_provenance import fingerprint
from services.field_matching import _shape, _inherit_descriptions, _has_custom_description

VERSION = 'approved-matcher-v1'

def _nested_label_conflict(field):
    return any(child.get('label',child.get('key')) != child.get('key') or _nested_label_conflict(child)
               for child in field.get('itemFields',[]))


def resolve_approved(fields, properties, *, root_instruction, document_kind, catalog):
    result=deepcopy(properties); audit={}
    entries=catalog.get('entries',[]) if catalog else []
    for field in fields:
        key=field['key'];explicit=field.get('standard_key');reason='no_approved_match';matches=[]
        if field.get('resolution')=='free' or _has_custom_description(field) or 'rule_ref'in field:
            reason='caller_override'
        else:
            for entry in entries:
                if entry.get('status')!='approved':continue
                identifiers=[entry['key'],*entry.get('approved_aliases',[])]
                if (explicit or key) not in identifiers:continue
                matches.append(entry)
            if len(matches)>1:reason='ambiguous'
            elif len(matches)==1:
                entry=matches[0];reason=''
                if document_kind!=entry.get('document_kind') or fingerprint(root_instruction)!=entry.get('root_sha256'):
                    reason='applicability_conflict'
                elif _shape(properties[key])!=_shape(entry['schema']):reason='shape_conflict'
                elif _nested_label_conflict(field):reason='nested_label_conflict'
                elif field.get('label') and field['label'] not in [key,entry['key'],*entry.get('approved_aliases',[])]:
                    reason='label_conflict'
                if not reason:result[key]=_inherit_descriptions(properties[key],entry['schema'])
        if explicit and reason:
            raise ValueError(f'{key}: explicit standard contradiction: {reason}')
        matched=not reason
        audit[key]={'caller_path':'/'+key.replace('~','~0').replace('/','~1'),'match_method':('explicit' if explicit else 'key_or_approved_alias') if matched else None,'catalog_version':(catalog or {}).get('version'),'standard_key':matches[0]['key'] if matched else None,'matcher_version':VERSION,'status':'matched'if matched else'free','reason':reason,
                    'standard_version':matches[0]['version']if matched else None,
                    'catalog_sha256':fingerprint(catalog or {}),'final_guidance':result[key].get('description',''),
                    'shape_check':'passed'if matched else'not_applied','scope_check':'passed'if matched else'not_applied'}
    return result,audit
