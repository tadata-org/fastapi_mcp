import json

import httpx
import pytest
from fastapi import FastAPI
from mcp.types import TextContent
from pydantic import BaseModel

from fastapi_mcp import FastApiMCP


class Options(BaseModel):
    limit: int = 10


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH"])
async def test_required_object_body_with_only_default_fields(method: str) -> None:
    app = FastAPI()

    @app.api_route("/reports/{report_id}", methods=[method], operation_id="report")
    async def report(report_id: int, options: Options, detail: bool = False):
        return {"id": report_id, "limit": options.limit, "detail": detail}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        mcp = FastApiMCP(app, http_client=client)
        result = await mcp._execute_api_tool(client, "report", {"report_id": 7, "detail": True}, mcp.operation_map)

    assert isinstance(result[0], TextContent)
    assert json.loads(result[0].text) == {"id": 7, "limit": 10, "detail": True}


@pytest.mark.asyncio
async def test_optional_object_body_can_still_be_omitted() -> None:
    app = FastAPI()

    @app.post("/reports", operation_id="report")
    async def report(options: Options | None = None):
        return {"omitted": options is None}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        mcp = FastApiMCP(app, http_client=client)
        result = await mcp._execute_api_tool(client, "report", {}, mcp.operation_map)

    assert isinstance(result[0], TextContent)
    assert json.loads(result[0].text) == {"omitted": True}
