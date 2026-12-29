import json

import httpx
import pytest
from fastapi import FastAPI

from fastapi_mcp import FastApiMCP
from fastapi_mcp.openapi.convert import convert_openapi_to_mcp_tools


def test_operation_overrides_a_shared_parameter_only_for_that_method():
    shared = {"in": "query", "name": "limit", "schema": {"type": "integer", "default": 5}}
    override = {"in": "query", "name": "limit", "schema": {"type": "integer"}, "required": True}
    path_item = {
        "parameters": [shared],
        "get": {"operationId": "list_items", "parameters": [override]},
        "delete": {"operationId": "delete_items"},
    }

    tools, operations = convert_openapi_to_mcp_tools({"paths": {"/items": path_item}})

    schemas = {tool.name: tool.inputSchema for tool in tools}
    assert schemas["list_items"]["required"] == ["limit"]
    assert "default" not in schemas["list_items"]["properties"]["limit"]
    assert schemas["delete_items"]["properties"]["limit"]["default"] == 5
    assert not schemas["delete_items"].get("required")
    assert operations["list_items"]["parameters"] == [override]
    assert operations["delete_items"]["parameters"] == [shared]


@pytest.mark.asyncio
async def test_shared_parameters_reach_the_http_request():
    app = FastAPI()

    @app.get("/items/{item_id}", operation_id="get_item")
    async def get_item(item_id: int, limit: int):
        return {"id": item_id, "limit": limit}

    schema = app.openapi()
    path_item = schema["paths"]["/items/{item_id}"]
    path_item["parameters"] = path_item["get"].pop("parameters")
    tools, operations = convert_openapi_to_mcp_tools(schema)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        result = await FastApiMCP(app)._execute_api_tool(client, "get_item", {"item_id": 12, "limit": 3}, operations)

    assert json.loads(result[0].text) == {"id": 12, "limit": 3}
    assert set(tools[0].inputSchema["required"]) == {"item_id", "limit"}
