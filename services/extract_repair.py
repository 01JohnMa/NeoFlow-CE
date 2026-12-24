"""Plan field-local repairs and merge them with frozen successful fields."""

from copy import deepcopy
from typing import Any, Mapping, Sequence

from services.extract_schema import Draft202012Validator, FORMAT_CHECKER, X_NEOFLOW_KEYWORDS


_FIELD_LOCAL_ROOT_KEYS = {
    "type", "properties", "required", "additionalProperties", "description",
    *X_NEOFLOW_KEYWORDS,
}


class FieldRepairError(ValueError):
    pass


def task_review_schema(schema: dict[str, Any]) -> dict[str, Any] | None:
    """Allow a sparse review patch while retaining original non-null field rules.

    Normalize review values with the original field schema, not this ``anyOf``
    projection. The caller records patch keys before the original null policy
    omits optional cleared fields, then uses the existing field repair merge.
    """
    if (
        schema.get("type") != "object"
        or set(schema) - _FIELD_LOCAL_ROOT_KEYS
        or not isinstance(schema.get("properties"), dict)
    ):
        return None
    result = deepcopy(schema)
    result.pop("required", None)
    result["properties"] = {
        key: {"anyOf": [node, {"type": "null"}]}
        for key, node in result["properties"].items()
    }
    result["additionalProperties"] = False
    return result


def field_repair_plan(
    schema: dict[str, Any],
    value: Any,
    business_issues: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Select top-level fields whose schema or explicit business checks failed.

    The caller applies its null policy first. Root constraints that depend on
    the complete object require the existing whole-result repair path.
    """
    if (
        not isinstance(value, dict)
        or schema.get("type") != "object"
        or set(schema) - _FIELD_LOCAL_ROOT_KEYS
    ):
        return None
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return None

    targets: set[str] = set()
    validator = Draft202012Validator(schema, format_checker=FORMAT_CHECKER)
    for error in validator.iter_errors(value):
        path = list(error.absolute_path)
        if path and isinstance(path[0], str) and path[0] in properties:
            targets.add(path[0])
        elif not path and error.validator == "required":
            missing = set(error.validator_value) - set(value)
            if not missing or missing - set(properties):
                return None
            targets.update(missing)
        else:
            return None

    for issue in business_issues or ():
        key = issue.get("key")
        if not isinstance(key, str) or key not in properties:
            return None
        targets.add(key)
    if not targets:
        return None

    fields = [key for key in properties if key in targets]
    subset = deepcopy(schema)
    subset["properties"] = {key: subset["properties"][key] for key in fields}
    if "required" in subset:
        subset["required"] = [key for key in subset["required"] if key in targets]
    subset["additionalProperties"] = False
    frozen = deepcopy({key: item for key, item in value.items() if key not in targets})
    return {"schema": subset, "fields": fields, "frozen": frozen}


def merge_field_repair(plan: dict[str, Any], repaired: Any) -> dict[str, Any]:
    """Validate the repair response and preserve every frozen field verbatim."""
    if not isinstance(repaired, dict):
        raise FieldRepairError("Field repair must return a JSON object")
    if set(repaired) - set(plan["fields"]):
        raise FieldRepairError("Field repair contains fields outside its target set")
    validator = Draft202012Validator(plan["schema"], format_checker=FORMAT_CHECKER)
    error = next(validator.iter_errors(repaired), None)
    if error is not None:
        raise FieldRepairError(f"Field repair failed {error.validator} validation")
    return {**deepcopy(plan["frozen"]), **deepcopy(repaired)}
