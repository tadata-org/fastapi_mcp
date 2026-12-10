from typing import Any, Dict

# Keywords that OpenAPI allows (or that FastAPI/Pydantic emits) but that are not
# valid JSON Schema 2020-12 keywords, or that strict MCP clients reject.
# `nullable` is handled separately since it changes the schema's meaning.
_OPENAPI_ONLY_KEYWORDS = frozenset(
    {
        "nullable",
        "example",
        "examples",
        "readOnly",
        "writeOnly",
        "discriminator",
        "xml",
        "externalDocs",
    }
)

# Annotation keywords that can be kept on a schema when it is rewritten.
_ANNOTATION_KEYWORDS = frozenset({"title", "description", "default", "deprecated", "$comment"})

# Keywords whose value is a single sub-schema.
_SCHEMA_KEYWORDS = (
    "items",
    "additionalProperties",
    "not",
    "contains",
    "propertyNames",
    "if",
    "then",
    "else",
    "unevaluatedItems",
    "unevaluatedProperties",
)

# Keywords whose value is a list of sub-schemas.
_SCHEMA_LIST_KEYWORDS = ("allOf", "anyOf", "oneOf", "prefixItems")

# Keywords whose value is a mapping of names to sub-schemas.
_SCHEMA_MAP_KEYWORDS = ("properties", "patternProperties", "$defs", "definitions", "dependentSchemas")


def get_single_param_type_from_schema(param_schema: Dict[str, Any]) -> str:
    """
    Get the type of a parameter from the schema.
    If the schema is a union type, return the first type.
    """
    if "anyOf" in param_schema:
        types = {schema.get("type") for schema in param_schema["anyOf"] if schema.get("type")}
        if "null" in types:
            types.remove("null")
        if types:
            return next(iter(types))
        return "string"
    return param_schema.get("type", "string")


def resolve_schema_references(schema_part: Dict[str, Any], reference_schema: Dict[str, Any]) -> Dict[str, Any]:
    """
    Resolve schema references in OpenAPI schemas.

    Args:
        schema_part: The part of the schema being processed that may contain references
        reference_schema: The complete schema used to resolve references from

    Returns:
        The schema with references resolved
    """
    # Make a copy to avoid modifying the input schema
    schema_part = schema_part.copy()

    # Handle $ref directly in the schema
    if "$ref" in schema_part:
        ref_path = schema_part["$ref"]
        # Standard OpenAPI references are in the format "#/components/schemas/ModelName"
        if ref_path.startswith("#/components/schemas/"):
            model_name = ref_path.split("/")[-1]
            if "components" in reference_schema and "schemas" in reference_schema["components"]:
                if model_name in reference_schema["components"]["schemas"]:
                    # Replace with the resolved schema
                    ref_schema = reference_schema["components"]["schemas"][model_name].copy()
                    # Remove the $ref key and merge with the original schema
                    schema_part.pop("$ref")
                    schema_part.update(ref_schema)

    # Recursively resolve references in all dictionary values
    for key, value in schema_part.items():
        if isinstance(value, dict):
            schema_part[key] = resolve_schema_references(value, reference_schema)
        elif isinstance(value, list):
            # Only process list items that are dictionaries since only they can contain refs
            schema_part[key] = [
                resolve_schema_references(item, reference_schema) if isinstance(item, dict) else item for item in value
            ]

    return schema_part


def clean_schema_for_display(schema: Dict[str, Any]) -> Dict[str, Any]:
    """
    Clean up a schema for display by removing internal fields.

    Args:
        schema: The schema to clean

    Returns:
        The cleaned schema
    """
    # Make a copy to avoid modifying the input schema
    schema = schema.copy()

    # Remove common internal fields that are not helpful for LLMs
    fields_to_remove = [
        "allOf",
        "anyOf",
        "oneOf",
        "nullable",
        "discriminator",
        "readOnly",
        "writeOnly",
        "xml",
        "externalDocs",
    ]
    for field in fields_to_remove:
        if field in schema:
            schema.pop(field)

    # Process nested properties
    if "properties" in schema:
        for prop_name, prop_schema in schema["properties"].items():
            if isinstance(prop_schema, dict):
                schema["properties"][prop_name] = clean_schema_for_display(prop_schema)

    # Process array items
    if "type" in schema and schema["type"] == "array" and "items" in schema:
        if isinstance(schema["items"], dict):
            schema["items"] = clean_schema_for_display(schema["items"])

    return schema


def generate_example_from_schema(schema: Dict[str, Any]) -> Any:
    """
    Generate a simple example response from a JSON schema.

    Args:
        schema: The JSON schema to generate an example from

    Returns:
        An example object based on the schema
    """
    if not schema or not isinstance(schema, dict):
        return None

    # Handle different types
    schema_type = schema.get("type")

    if schema_type == "object":
        result = {}
        if "properties" in schema:
            for prop_name, prop_schema in schema["properties"].items():
                # Generate an example for each property
                prop_example = generate_example_from_schema(prop_schema)
                if prop_example is not None:
                    result[prop_name] = prop_example
        return result

    elif schema_type == "array":
        if "items" in schema:
            # Generate a single example item
            item_example = generate_example_from_schema(schema["items"])
            if item_example is not None:
                return [item_example]
        return []

    elif schema_type == "string":
        # Check if there's a format
        format_type = schema.get("format")
        if format_type == "date-time":
            return "2023-01-01T00:00:00Z"
        elif format_type == "date":
            return "2023-01-01"
        elif format_type == "email":
            return "user@example.com"
        elif format_type == "uri":
            return "https://example.com"
        # Use title or property name if available
        return schema.get("title", "string")

    elif schema_type == "integer":
        return 1

    elif schema_type == "number":
        return 1.0

    elif schema_type == "boolean":
        return True

    elif schema_type == "null":
        return None

    # Default case
    return None


def normalize_schema_for_mcp(schema: Dict[str, Any]) -> Dict[str, Any]:
    """
    Normalize an OpenAPI-derived schema into a valid JSON Schema 2020-12 schema.

    MCP tool input schemas are sent to clients that validate them as JSON Schema
    2020-12. OpenAPI allows constructs that JSON Schema does not (e.g. ``nullable``)
    and FastAPI/Pydantic emit annotation keywords that strict clients reject (e.g.
    ``example``, ``examples``, ``readOnly``, ``writeOnly``). This function:

    - removes OpenAPI-only keywords, recursively;
    - rewrites ``nullable: true`` as a JSON Schema nullability construct
      (a ``type`` union or an added ``{"type": "null"}`` union member);
    - infers a missing ``type`` from ``properties``/``items``/``enum``;
    - deduplicates ``required`` entries;
    - adds the 2020-12 ``$schema`` identifier to the top-level schema.

    Args:
        schema: The schema to normalize

    Returns:
        A normalized copy of the schema
    """
    if not isinstance(schema, dict):
        return schema

    normalized = _normalize_schema_node(schema)
    normalized.setdefault("$schema", "https://json-schema.org/draft/2020-12/schema")
    return normalized


def _normalize_schema_node(schema: Dict[str, Any]) -> Dict[str, Any]:
    """Recursively normalize a single schema node. Returns a new dictionary."""
    schema = schema.copy()

    # Recurse into every place that can hold a sub-schema.
    for key in _SCHEMA_MAP_KEYWORDS:
        value = schema.get(key)
        if isinstance(value, dict):
            schema[key] = {
                name: _normalize_schema_node(sub_schema) if isinstance(sub_schema, dict) else sub_schema
                for name, sub_schema in value.items()
            }

    for key in _SCHEMA_LIST_KEYWORDS:
        value = schema.get(key)
        if isinstance(value, list):
            schema[key] = [
                _normalize_schema_node(sub_schema) if isinstance(sub_schema, dict) else sub_schema
                for sub_schema in value
            ]

    for key in _SCHEMA_KEYWORDS:
        value = schema.get(key)
        if isinstance(value, dict):
            schema[key] = _normalize_schema_node(value)

    nullable = schema.pop("nullable", False) is True

    for key in _OPENAPI_ONLY_KEYWORDS:
        schema.pop(key, None)

    _infer_schema_type(schema)

    if nullable:
        _add_null_type(schema)

    _dedupe_required(schema)

    return schema


def _infer_schema_type(schema: Dict[str, Any]) -> None:
    """Add a ``type`` when it can be inferred from the schema's structure."""
    if "type" in schema:
        return

    # Combinators and references already describe the type.
    if any(key in schema for key in ("anyOf", "oneOf", "allOf", "not", "$ref")):
        return

    if "properties" in schema or "additionalProperties" in schema or "patternProperties" in schema:
        schema["type"] = "object"
        return

    if "items" in schema or "prefixItems" in schema:
        schema["type"] = "array"
        return

    enum_values = schema.get("enum")
    if isinstance(enum_values, list) and enum_values:
        enum_types = {_json_type_of(value) for value in enum_values}
        if len(enum_types) == 1:
            enum_type = enum_types.pop()
            if enum_type:
                schema["type"] = enum_type


def _json_type_of(value: Any) -> str | None:
    """Map a Python value to its JSON Schema type name."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return None


def _add_null_type(schema: Dict[str, Any]) -> None:
    """Express nullability on a schema in place."""
    schema_type = schema.get("type")

    if isinstance(schema_type, str):
        if schema_type != "null":
            schema["type"] = [schema_type, "null"]
        return

    if isinstance(schema_type, list):
        if "null" not in schema_type:
            schema["type"] = [*schema_type, "null"]
        return

    for key in ("anyOf", "oneOf"):
        variants = schema.get(key)
        if isinstance(variants, list):
            if not any(isinstance(variant, dict) and variant.get("type") == "null" for variant in variants):
                variants.append({"type": "null"})
            return

    # No type or combinator to extend: wrap the schema, keeping annotations outside.
    annotations = {key: schema.pop(key) for key in list(schema) if key in _ANNOTATION_KEYWORDS}
    original = dict(schema)
    schema.clear()
    schema["anyOf"] = [original, {"type": "null"}]
    schema.update(annotations)


def _dedupe_required(schema: Dict[str, Any]) -> None:
    """Deduplicate a ``required`` list in place."""
    required = schema.get("required")
    if isinstance(required, list):
        schema["required"] = list(dict.fromkeys(item for item in required if isinstance(item, str)))
