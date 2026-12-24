"""Schema→retrieval-query mapping: the single source of truth shared by the
deterministic source-page router and the Agentic initial search.

Both retrieval paths must start from identical query semantics so their
quality measurements stay comparable (ADR-0011).
"""

from typing import Any, Dict, Mapping


def _escape_pointer_token(value: str) -> str:
    return value.replace("~", "~0").replace("/", "~1")


def field_query_description(schema: Mapping[str, Any]) -> str:
    """Keep explicit formatting/completeness instructions out of semantic search."""
    rule = schema.get("x-neoflow-field-rule")
    if isinstance(rule, Mapping) and isinstance(rule.get("source_description"), str):
        return rule["source_description"]
    return schema.get("description", "")


def task_field_queries(schema: Mapping[str, Any]) -> Dict[str, str]:
    """Build versioned task queries while preserving legacy router queries."""
    queries: Dict[str, str] = {}

    def visit(node: Mapping[str, Any], path: str, context: str = "") -> None:
        description = field_query_description(node)
        properties = node.get("properties")
        if isinstance(properties, Mapping):
            child_context = " ".join(filter(None, (context, description))) if path else context
            for key, child in sorted(properties.items()):
                if isinstance(child, Mapping):
                    token = _escape_pointer_token(str(key))
                    visit(child, f"{path}/{token}" if path else token, child_context)
            return
        items = node.get("items")
        if isinstance(items, Mapping):
            visit(items, f"{path}/*", " ".join(filter(None, (context, description))))
            return
        if path:
            enum = node.get("enum")
            values = " ".join(str(item) for item in enum if item is not None) if isinstance(enum, list) else ""
            parts = " ".join(str(value) for value in (path, context, description, values) if value)
            queries[path] = " ".join(dict.fromkeys(parts.split()))

    if isinstance(schema, Mapping):
        visit(schema, "")
    return queries
