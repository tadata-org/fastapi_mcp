import json

import httpx
import pytest
from fastapi import FastAPI, Header, Request
from mcp.types import TextContent
from pydantic import BaseModel

from fastapi_mcp import FastApiMCP


class Selection(BaseModel):
    ids: list[int]


@pytest.mark.asyncio
@pytest.mark.parametrize("ids", [[11, 22], []])
async def test_delete_tool_forwards_json_body(ids: list[int]) -> None:
    app = FastAPI()

    @app.delete("/buckets/{bucket_id}/items", operation_id="remove_items")
    async def remove_items(
        bucket_id: int, selection: Selection, dry_run: bool = False, x_request_id: str = Header()
    ) -> dict:
        return {"bucket_id": bucket_id, "ids": selection.ids, "dry_run": dry_run, "request_id": x_request_id}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        mcp = FastApiMCP(app, http_client=client)
        tool = next(tool for tool in mcp.tools if tool.name == "remove_items")
        assert "ids" in tool.inputSchema["required"]
        arguments = {"bucket_id": 7, "ids": ids, "dry_run": True, "x-request-id": "fixture"}

        result = await mcp._execute_api_tool(client, tool.name, arguments, mcp.operation_map)

        assert isinstance(result[0], TextContent)
        assert json.loads(result[0].text) == {"bucket_id": 7, "ids": ids, "dry_run": True, "request_id": "fixture"}
        assert arguments["ids"] == ids


@pytest.mark.asyncio
async def test_delete_tool_without_body_still_sends_no_body() -> None:
    app = FastAPI()

    @app.delete("/items/{item_id}", operation_id="remove_item")
    async def remove_item(item_id: int, request: Request) -> dict:
        return {"item_id": item_id, "body": (await request.body()).decode()}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        mcp = FastApiMCP(app, http_client=client)
        result = await mcp._execute_api_tool(client, "remove_item", {"item_id": 7}, mcp.operation_map)

        assert isinstance(result[0], TextContent)
        assert json.loads(result[0].text) == {"item_id": 7, "body": ""}
