import json
from typing import Dict

from fastapi import FastAPI, Header
import mcp.types as types
import pytest
from pydantic import AnyUrl

from fastapi_mcp import FastApiMCP
from fastapi_mcp.types import HTTPRequestInfo


def _make_app() -> FastAPI:
    app = FastAPI(title="Resource Test App")

    @app.get("/items/", operation_id="list_items", tags=["items"])
    async def list_items(limit: int = 10):
        return [{"id": 1, "limit": limit}]

    @app.get("/items/{item_id}", operation_id="get_item", tags=["items"])
    async def get_item(item_id: int, authorization: str | None = Header(default=None)):
        return {"id": item_id, "auth": authorization}

    @app.post("/items/", operation_id="create_item", tags=["items"])
    async def create_item(payload: Dict[str, str]):
        return payload

    @app.get("/health", operation_id="health_check", tags=["system"])
    async def health():
        return {"status": "ok"}

    return app


def test_resource_operations_selection():
    app = _make_app()
    mcp = FastApiMCP(app, resource_operations=["list_items", "get_item"])

    assert [r.name for r in mcp.resources] == ["list_items"]
    assert str(mcp.resources[0].uri) == "fastapi:///items/"
    assert [rt.name for rt in mcp.resource_templates] == ["get_item"]
    assert mcp.resource_templates[0].uriTemplate == "fastapi:///items/{item_id}"

    tool_names = {t.name for t in mcp.tools}
    assert "list_items" not in tool_names
    assert "get_item" not in tool_names
    assert "create_item" in tool_names
    assert "health_check" in tool_names


def test_resource_tags_selects_only_get_operations():
    app = _make_app()
    mcp = FastApiMCP(app, resource_tags=["items"])

    assert {r.name for r in mcp.resources} == {"list_items"}
    assert {rt.name for rt in mcp.resource_templates} == {"get_item"}
    tool_names = {t.name for t in mcp.tools}
    assert "create_item" in tool_names
    assert "health_check" in tool_names
    assert "list_items" not in tool_names


def test_non_get_in_resource_operations_raises():
    app = _make_app()
    with pytest.raises(ValueError, match="only GET operations are supported"):
        FastApiMCP(app, resource_operations=["create_item"])


@pytest.mark.asyncio
async def test_read_static_and_template_resources():
    app = _make_app()
    mcp = FastApiMCP(app, resource_operations=["list_items", "get_item"])

    static_contents = await mcp._read_api_resource(mcp._http_client, AnyUrl("fastapi:///items/?limit=5"))
    assert len(static_contents) == 1
    assert static_contents[0].mime_type == "application/json"
    assert json.loads(static_contents[0].content) == [{"id": 1, "limit": 5}]

    req_info = HTTPRequestInfo(
        method="POST",
        path="/mcp",
        headers={"authorization": "Bearer secret"},
        cookies={},
        query_params={},
        body=None,
    )
    tmpl_contents = await mcp._read_api_resource(
        mcp._http_client,
        AnyUrl("fastapi:///items/42"),
        http_request_info=req_info,
    )
    assert len(tmpl_contents) == 1
    assert json.loads(tmpl_contents[0].content) == {"id": 42, "auth": "Bearer secret"}


@pytest.mark.asyncio
async def test_read_unknown_resource_raises():
    app = _make_app()
    mcp = FastApiMCP(app, resource_operations=["list_items"])
    with pytest.raises(ValueError, match="Unknown resource"):
        await mcp._read_api_resource(mcp._http_client, AnyUrl("fastapi:///missing"))


@pytest.mark.asyncio
async def test_mcp_server_resource_handlers_registered():
    app = _make_app()
    mcp = FastApiMCP(app, resource_operations=["list_items", "get_item"])

    assert types.ListResourcesRequest in mcp.server.request_handlers
    assert types.ListResourceTemplatesRequest in mcp.server.request_handlers
    assert types.ReadResourceRequest in mcp.server.request_handlers

    list_res = await mcp.server.request_handlers[types.ListResourcesRequest](
        types.ListResourcesRequest(method="resources/list")
    )
    assert [r.name for r in list_res.root.resources] == ["list_items"]

    list_tmpl = await mcp.server.request_handlers[types.ListResourceTemplatesRequest](
        types.ListResourceTemplatesRequest(method="resources/templates/list")
    )
    assert [rt.name for rt in list_tmpl.root.resourceTemplates] == ["get_item"]

    read_res = await mcp.server.request_handlers[types.ReadResourceRequest](
        types.ReadResourceRequest(
            method="resources/read",
            params=types.ReadResourceRequestParams(uri=AnyUrl("fastapi:///items/7")),
        )
    )
    assert json.loads(read_res.root.contents[0].text) == {"id": 7, "auth": None}


@pytest.mark.asyncio
async def test_read_resource_http_error_raises_runtime_error():
    app = FastAPI(title="Error Resource App")

    @app.get("/broken/{item_id}", operation_id="get_broken")
    async def get_broken(item_id: int):
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail=f"missing {item_id}")

    mcp = FastApiMCP(app, resource_operations=["get_broken"])
    with pytest.raises(RuntimeError, match="Status code: 404"):
        await mcp._read_api_resource(mcp._http_client, AnyUrl("fastapi:///broken/99"))


@pytest.mark.asyncio
async def test_read_template_resource_missing_path_raises_value_error():
    app = _make_app()
    mcp = FastApiMCP(app, resource_operations=["get_item"])
    pattern, details = mcp._resource_template_matchers[0]
    details["path"] = None
    mcp._resource_template_matchers[0] = (pattern, details)

    with pytest.raises(ValueError, match="missing a valid path"):
        await mcp._read_api_resource(mcp._http_client, AnyUrl("fastapi:///items/1"))
