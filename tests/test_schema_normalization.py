from typing import Any, Dict

from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi
from jsonschema import Draft202012Validator

from fastapi_mcp.openapi.convert import convert_openapi_to_mcp_tools
from fastapi_mcp.openapi.utils import normalize_schema_for_mcp

OPENAPI_ONLY_KEYWORDS = (
    "nullable",
    "example",
    "examples",
    "readOnly",
    "writeOnly",
    "discriminator",
    "xml",
    "externalDocs",
)


def assert_no_openapi_only_keywords(schema: Any) -> None:
    if isinstance(schema, dict):
        for keyword in OPENAPI_ONLY_KEYWORDS:
            assert keyword not in schema, f"OpenAPI-only keyword {keyword!r} leaked into {schema}"
        for value in schema.values():
            assert_no_openapi_only_keywords(value)
    elif isinstance(schema, list):
        for item in schema:
            assert_no_openapi_only_keywords(item)


def test_normalize_does_not_mutate_input() -> None:
    original = {"type": "string", "nullable": True, "example": "abc"}

    normalized = normalize_schema_for_mcp(original)

    assert original == {"type": "string", "nullable": True, "example": "abc"}
    assert normalized["type"] == ["string", "null"]
    assert "nullable" not in normalized
    assert "example" not in normalized


def test_nullable_string_becomes_type_union() -> None:
    normalized = normalize_schema_for_mcp({"type": "string", "nullable": True})

    assert normalized["type"] == ["string", "null"]
    assert normalized["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    Draft202012Validator.check_schema(normalized)


def test_nullable_array_preserves_items_recursively() -> None:
    normalized = normalize_schema_for_mcp(
        {
            "type": "array",
            "items": {"type": "integer", "nullable": True},
            "nullable": True,
        }
    )

    assert normalized["type"] == ["array", "null"]
    assert normalized["items"]["type"] == ["integer", "null"]
    assert "$schema" not in normalized["items"]
    Draft202012Validator.check_schema(normalized)


def test_nullable_object_preserves_properties_and_required() -> None:
    normalized = normalize_schema_for_mcp(
        {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name", "name"],
            "nullable": True,
        }
    )

    assert normalized["type"] == ["object", "null"]
    assert normalized["properties"]["name"] == {"type": "string"}
    assert normalized["required"] == ["name"]
    Draft202012Validator.check_schema(normalized)


def test_anyof_variants_are_recursed_but_union_is_preserved() -> None:
    normalized = normalize_schema_for_mcp(
        {"anyOf": [{"type": "string", "example": "a value"}, {"type": "null"}]}
    )

    assert normalized["anyOf"] == [{"type": "string"}, {"type": "null"}]
    Draft202012Validator.check_schema(normalized)


def test_nullable_anyof_keeps_union_and_adds_null_variant() -> None:
    normalized = normalize_schema_for_mcp(
        {"anyOf": [{"type": "array", "items": {"type": "number"}}], "nullable": True}
    )

    assert normalized["anyOf"] == [{"type": "array", "items": {"type": "number"}}, {"type": "null"}]
    Draft202012Validator.check_schema(normalized)


def test_openapi_only_keywords_are_removed_recursively() -> None:
    normalized = normalize_schema_for_mcp(
        {
            "type": "object",
            "properties": {
                "name": {"type": "string", "example": "a name", "readOnly": True},
                "tags": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "integer", "examples": [1], "writeOnly": True},
                        },
                        "discriminator": {"propertyName": "id"},
                    },
                },
            },
            "xml": {"name": "root"},
        }
    )

    assert_no_openapi_only_keywords(normalized)
    assert normalized["properties"]["name"] == {"type": "string"}
    assert normalized["properties"]["tags"]["items"]["properties"]["id"] == {"type": "integer"}
    Draft202012Validator.check_schema(normalized)


def test_missing_type_is_inferred_from_structure() -> None:
    from_properties = normalize_schema_for_mcp({"properties": {"a": {"type": "string"}}})
    assert from_properties["type"] == "object"

    from_items = normalize_schema_for_mcp({"items": {"type": "string"}})
    assert from_items["type"] == "array"

    from_enum = normalize_schema_for_mcp({"enum": ["a", "b"]})
    assert from_enum["type"] == "string"


def test_convert_openapi_to_mcp_tools_emits_2020_12_input_schemas() -> None:
    openapi_schema: Dict[str, Any] = {
        "openapi": "3.0.2",
        "info": {"title": "Test API", "version": "1.0.0"},
        "paths": {
            "/items": {
                "post": {
                    "operationId": "create_item",
                    "summary": "Create an item",
                    "parameters": [
                        {
                            "name": "q",
                            "in": "query",
                            "required": False,
                            "schema": {"type": "string", "nullable": True, "example": "search"},
                        }
                    ],
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "tags": {
                                            "anyOf": [
                                                {"type": "array", "items": {"type": "string"}},
                                                {"type": "null"},
                                            ]
                                        },
                                        "secret": {"type": "string", "writeOnly": True},
                                        "id": {"type": "integer", "readOnly": True},
                                        "nested": {
                                            "type": "object",
                                            "nullable": True,
                                            "properties": {
                                                "value": {"type": "number", "examples": [1.5]},
                                            },
                                        },
                                    },
                                    "required": ["tags"],
                                }
                            }
                        }
                    },
                    "responses": {"200": {"description": "OK"}},
                }
            }
        },
    }

    tools, _ = convert_openapi_to_mcp_tools(openapi_schema)

    assert len(tools) == 1
    tool = tools[0]
    assert tool.inputSchema is not None

    Draft202012Validator.check_schema(tool.inputSchema)
    assert_no_openapi_only_keywords(tool.inputSchema)
    assert tool.inputSchema["$schema"] == "https://json-schema.org/draft/2020-12/schema"

    properties = tool.inputSchema["properties"]
    assert properties["q"]["type"] == ["string", "null"]
    assert "anyOf" in properties["tags"]
    assert properties["tags"]["anyOf"][0] == {"type": "array", "items": {"type": "string"}}
    assert properties["nested"]["type"] == ["object", "null"]
    assert properties["nested"]["properties"]["value"]["type"] == "number"
    assert properties["secret"] == {"type": "string", "title": "secret"}
    assert properties["id"] == {"type": "integer", "title": "id"}


def test_all_tools_from_complex_app_are_valid_2020_12(complex_fastapi_app: FastAPI) -> None:
    openapi_schema = get_openapi(
        title=complex_fastapi_app.title,
        version=complex_fastapi_app.version,
        openapi_version=complex_fastapi_app.openapi_version,
        description=complex_fastapi_app.description,
        routes=complex_fastapi_app.routes,
    )

    tools, _ = convert_openapi_to_mcp_tools(openapi_schema)

    assert tools
    for tool in tools:
        Draft202012Validator.check_schema(tool.inputSchema)
        assert_no_openapi_only_keywords(tool.inputSchema)
