import json
import re
from urllib.parse import parse_qs, urlparse
import httpx
from typing import Dict, Optional, Any, List, Pattern, Tuple, Union, Literal, Sequence
from typing_extensions import Annotated, Doc

from fastapi import FastAPI, Request, APIRouter, params
from fastapi.openapi.utils import get_openapi
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.server.lowlevel.server import Server
import mcp.types as types
from pydantic import AnyUrl

from fastapi_mcp.openapi.convert import convert_openapi_to_mcp_resources, convert_openapi_to_mcp_tools
from fastapi_mcp.transport.sse import FastApiSseTransport
from fastapi_mcp.transport.http import FastApiHttpSessionManager
from fastapi_mcp.types import HTTPRequestInfo, AuthConfig

import logging


logger = logging.getLogger(__name__)


def _compile_uri_template(uri_template: str) -> Pattern[str]:
    """Compile an RFC 6570-style path template into a regex matching concrete URIs."""
    parts = re.split(r"(\{[^}]+\})", uri_template)
    regex_parts = []
    for part in parts:
        if part.startswith("{") and part.endswith("}"):
            param_name = part[1:-1]
            regex_parts.append(f"(?P<{re.escape(param_name)}>[^/]+)")
        else:
            regex_parts.append(re.escape(part))
    return re.compile("^" + "".join(regex_parts) + "$")


class FastApiMCP:
    """
    Create an MCP server from a FastAPI app.
    """

    def __init__(
        self,
        fastapi: Annotated[
            FastAPI,
            Doc("The FastAPI application to create an MCP server from"),
        ],
        name: Annotated[
            Optional[str],
            Doc("Name for the MCP server (defaults to app.title)"),
        ] = None,
        description: Annotated[
            Optional[str],
            Doc("Description for the MCP server (defaults to app.description)"),
        ] = None,
        describe_all_responses: Annotated[
            bool,
            Doc("Whether to include all possible response schemas in tool descriptions"),
        ] = False,
        describe_full_response_schema: Annotated[
            bool,
            Doc("Whether to include full json schema for responses in tool descriptions"),
        ] = False,
        http_client: Annotated[
            Optional[httpx.AsyncClient],
            Doc(
                """
                Optional custom HTTP client to use for API calls to the FastAPI app.
                Has to be an instance of `httpx.AsyncClient`.
                """
            ),
        ] = None,
        include_operations: Annotated[
            Optional[List[str]],
            Doc("List of operation IDs to include as MCP tools. Cannot be used with exclude_operations."),
        ] = None,
        exclude_operations: Annotated[
            Optional[List[str]],
            Doc("List of operation IDs to exclude from MCP tools. Cannot be used with include_operations."),
        ] = None,
        include_tags: Annotated[
            Optional[List[str]],
            Doc("List of tags to include as MCP tools. Cannot be used with exclude_tags."),
        ] = None,
        exclude_tags: Annotated[
            Optional[List[str]],
            Doc("List of tags to exclude from MCP tools. Cannot be used with include_tags."),
        ] = None,
        resource_operations: Annotated[
            Optional[List[str]],
            Doc("List of GET operation IDs to expose as MCP resources instead of tools."),
        ] = None,
        resource_tags: Annotated[
            Optional[List[str]],
            Doc("List of tags whose GET operations should be exposed as MCP resources instead of tools."),
        ] = None,
        auth_config: Annotated[
            Optional[AuthConfig],
            Doc("Configuration for MCP authentication"),
        ] = None,
        headers: Annotated[
            List[str],
            Doc(
                """
                List of HTTP header names to forward from the incoming MCP request into each tool invocation.
                Only headers in this allowlist will be forwarded. Defaults to ['authorization'].
                """
            ),
        ] = ["authorization"],
    ):
        # Validate operation and tag filtering options
        if include_operations is not None and exclude_operations is not None:
            raise ValueError("Cannot specify both include_operations and exclude_operations")

        if include_tags is not None and exclude_tags is not None:
            raise ValueError("Cannot specify both include_tags and exclude_tags")

        self.operation_map: Dict[str, Dict[str, Any]]
        self.tools: List[types.Tool]
        self.resources: List[types.Resource]
        self.resource_templates: List[types.ResourceTemplate]
        self.resource_map: Dict[str, Dict[str, Any]]
        self._resource_template_matchers: List[Tuple[Pattern[str], Dict[str, Any]]]
        self.server: Server

        self.fastapi = fastapi
        self.name = name or self.fastapi.title or "FastAPI MCP"
        self.description = description or self.fastapi.description

        self._base_url = "http://apiserver"
        self._describe_all_responses = describe_all_responses
        self._describe_full_response_schema = describe_full_response_schema
        self._include_operations = include_operations
        self._exclude_operations = exclude_operations
        self._include_tags = include_tags
        self._exclude_tags = exclude_tags
        self._resource_operations = resource_operations
        self._resource_tags = resource_tags
        self._auth_config = auth_config

        if self._auth_config:
            self._auth_config = self._auth_config.model_validate(self._auth_config)

        self._http_client = http_client or httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.fastapi, raise_app_exceptions=False),
            base_url=self._base_url,
            timeout=10.0,
        )

        self._forward_headers = {h.lower() for h in headers}
        self._http_transport: FastApiHttpSessionManager | None = None  # Store reference to HTTP transport for cleanup

        self.setup_server()

    def _extract_http_request_info(self, mcp_server: Server) -> Optional[HTTPRequestInfo]:
        """Extract HTTP request metadata from the current MCP server request context."""
        try:
            request_context = mcp_server.request_context
            if request_context and hasattr(request_context, "request"):
                http_request = request_context.request
                if http_request and hasattr(http_request, "method"):
                    http_request_info = HTTPRequestInfo(
                        method=http_request.method,
                        path=http_request.url.path,
                        headers=dict(http_request.headers),
                        cookies=http_request.cookies,
                        query_params=dict(http_request.query_params),
                        body=None,
                    )
                    logger.debug(
                        f"Extracted HTTP request info from context: {http_request_info.method} {http_request_info.path}"
                    )
                    return http_request_info
        except (LookupError, AttributeError) as e:
            logger.error(f"Could not extract HTTP request info from context: {e}")
        return None

    def _select_resource_operations(
        self,
        resource_operation_map: Dict[str, Dict[str, Any]],
    ) -> set[str]:
        """Determine which GET operation IDs should be exposed as MCP resources."""
        if self._resource_operations is None and self._resource_tags is None:
            return set()

        selected: set[str] = set()

        if self._resource_operations is not None:
            for op_id in self._resource_operations:
                if op_id in self.operation_map and self.operation_map[op_id]["method"] != "get":
                    method = self.operation_map[op_id]["method"].upper()
                    raise ValueError(
                        f"Operation '{op_id}' uses HTTP {method} and cannot be exposed as an MCP resource; "
                        "only GET operations are supported"
                    )
                if op_id in resource_operation_map:
                    selected.add(op_id)

        if self._resource_tags is not None:
            target_tags = set(self._resource_tags)
            for op_id, details in resource_operation_map.items():
                if target_tags & set(details.get("tags", [])):
                    selected.add(op_id)

        if self._exclude_operations is not None:
            selected -= set(self._exclude_operations)
        if self._exclude_tags is not None:
            excluded_tags = set(self._exclude_tags)
            selected = {
                op_id
                for op_id in selected
                if not (excluded_tags & set(resource_operation_map[op_id].get("tags", [])))
            }

        return selected

    def setup_server(self) -> None:
        openapi_schema = get_openapi(
            title=self.fastapi.title,
            version=self.fastapi.version,
            openapi_version=self.fastapi.openapi_version,
            description=self.fastapi.description,
            routes=self.fastapi.routes,
        )

        all_tools, self.operation_map = convert_openapi_to_mcp_tools(
            openapi_schema,
            describe_all_responses=self._describe_all_responses,
            describe_full_response_schema=self._describe_full_response_schema,
        )

        # Filter tools based on operation IDs and tags
        self.tools = self._filter_tools(all_tools, openapi_schema)

        all_resources, all_templates, resource_operation_map = convert_openapi_to_mcp_resources(
            openapi_schema,
            describe_all_responses=self._describe_all_responses,
            describe_full_response_schema=self._describe_full_response_schema,
        )
        selected_resource_ops = self._select_resource_operations(resource_operation_map)

        self.resources = [r for r in all_resources if r.name in selected_resource_ops]
        self.resource_templates = [rt for rt in all_templates if rt.name in selected_resource_ops]
        self.resource_map = {}
        self._resource_template_matchers = []
        for op_id in selected_resource_ops:
            details = resource_operation_map[op_id]
            if details["is_template"]:
                self._resource_template_matchers.append((_compile_uri_template(details["uri"]), details))
            else:
                self.resource_map[details["uri"]] = details

        if selected_resource_ops:
            self.tools = [tool for tool in self.tools if tool.name not in selected_resource_ops]
            self.operation_map = {
                op_id: details for op_id, details in self.operation_map.items() if op_id not in selected_resource_ops
            }

        mcp_server: Server = Server(self.name, self.description)

        @mcp_server.list_tools()
        async def handle_list_tools() -> List[types.Tool]:
            return self.tools

        @mcp_server.call_tool()
        async def handle_call_tool(
            name: str, arguments: Dict[str, Any]
        ) -> List[Union[types.TextContent, types.ImageContent, types.EmbeddedResource]]:
            http_request_info = self._extract_http_request_info(mcp_server)

            return await self._execute_api_tool(
                client=self._http_client,
                tool_name=name,
                arguments=arguments,
                operation_map=self.operation_map,
                http_request_info=http_request_info,
            )

        if self._resource_operations is not None or self._resource_tags is not None:

            @mcp_server.list_resources()
            async def handle_list_resources() -> List[types.Resource]:
                return self.resources

            @mcp_server.list_resource_templates()
            async def handle_list_resource_templates() -> List[types.ResourceTemplate]:
                return self.resource_templates

            @mcp_server.read_resource()
            async def handle_read_resource(uri: AnyUrl) -> List[ReadResourceContents]:
                http_request_info = self._extract_http_request_info(mcp_server)
                return await self._read_api_resource(
                    client=self._http_client,
                    uri=uri,
                    http_request_info=http_request_info,
                )

        self.server = mcp_server

    def _register_mcp_connection_endpoint_sse(
        self,
        router: FastAPI | APIRouter,
        transport: FastApiSseTransport,
        mount_path: str,
        dependencies: Optional[Sequence[params.Depends]],
    ):
        @router.get(mount_path, include_in_schema=False, operation_id="mcp_connection", dependencies=dependencies)
        async def handle_mcp_connection(request: Request):
            async with transport.connect_sse(request.scope, request.receive, request._send) as (reader, writer):
                await self.server.run(
                    reader,
                    writer,
                    self.server.create_initialization_options(notification_options=None, experimental_capabilities={}),
                    raise_exceptions=False,
                )

    def _register_mcp_messages_endpoint_sse(
        self,
        router: FastAPI | APIRouter,
        transport: FastApiSseTransport,
        mount_path: str,
        dependencies: Optional[Sequence[params.Depends]],
    ):
        @router.post(
            f"{mount_path}/messages/",
            include_in_schema=False,
            operation_id="mcp_messages",
            dependencies=dependencies,
        )
        async def handle_post_message(request: Request):
            return await transport.handle_fastapi_post_message(request)

    def _register_mcp_endpoints_sse(
        self,
        router: FastAPI | APIRouter,
        transport: FastApiSseTransport,
        mount_path: str,
        dependencies: Optional[Sequence[params.Depends]],
    ):
        self._register_mcp_connection_endpoint_sse(router, transport, mount_path, dependencies)
        self._register_mcp_messages_endpoint_sse(router, transport, mount_path, dependencies)

    def _register_mcp_http_endpoint(
        self,
        router: FastAPI | APIRouter,
        transport: FastApiHttpSessionManager,
        mount_path: str,
        dependencies: Optional[Sequence[params.Depends]],
    ):
        @router.api_route(
            mount_path,
            methods=["GET", "POST", "DELETE"],
            include_in_schema=False,
            operation_id="mcp_http",
            dependencies=dependencies,
        )
        async def handle_mcp_streamable_http(request: Request):
            return await transport.handle_fastapi_request(request)

    def _register_mcp_endpoints_http(
        self,
        router: FastAPI | APIRouter,
        transport: FastApiHttpSessionManager,
        mount_path: str,
        dependencies: Optional[Sequence[params.Depends]],
    ):
        self._register_mcp_http_endpoint(router, transport, mount_path, dependencies)

    def _setup_auth_2025_03_26(self):
        from fastapi_mcp.auth.proxy import (
            setup_oauth_custom_metadata,
            setup_oauth_metadata_proxy,
            setup_oauth_authorize_proxy,
            setup_oauth_fake_dynamic_register_endpoint,
        )

        if self._auth_config:
            if self._auth_config.custom_oauth_metadata:
                setup_oauth_custom_metadata(
                    app=self.fastapi,
                    auth_config=self._auth_config,
                    metadata=self._auth_config.custom_oauth_metadata,
                )

            elif self._auth_config.setup_proxies:
                assert self._auth_config.client_id is not None

                metadata_url = self._auth_config.oauth_metadata_url
                if not metadata_url:
                    metadata_url = f"{self._auth_config.issuer}{self._auth_config.metadata_path}"

                setup_oauth_metadata_proxy(
                    app=self.fastapi,
                    metadata_url=metadata_url,
                    path=self._auth_config.metadata_path,
                    register_path="/oauth/register" if self._auth_config.setup_fake_dynamic_registration else None,
                )
                setup_oauth_authorize_proxy(
                    app=self.fastapi,
                    client_id=self._auth_config.client_id,
                    authorize_url=self._auth_config.authorize_url,
                    audience=self._auth_config.audience,
                    default_scope=self._auth_config.default_scope,
                )
                if self._auth_config.setup_fake_dynamic_registration:
                    assert self._auth_config.client_secret is not None
                    setup_oauth_fake_dynamic_register_endpoint(
                        app=self.fastapi,
                        client_id=self._auth_config.client_id,
                        client_secret=self._auth_config.client_secret,
                    )

    def _setup_auth(self):
        if self._auth_config:
            if self._auth_config.version == "2025-03-26":
                self._setup_auth_2025_03_26()
            else:
                raise ValueError(
                    f"Unsupported MCP spec version: {self._auth_config.version}. Please check your AuthConfig."
                )
        else:
            logger.info("No auth config provided, skipping auth setup")

    def mount_http(
        self,
        router: Annotated[
            Optional[FastAPI | APIRouter],
            Doc(
                """
                The FastAPI app or APIRouter to mount the MCP server to. If not provided, the MCP
                server will be mounted to the FastAPI app.
                """
            ),
        ] = None,
        mount_path: Annotated[
            str,
            Doc(
                """
                Path where the MCP server will be mounted.
                Mount path is appended to the root path of FastAPI router, or to the prefix of APIRouter.
                Defaults to '/mcp'.
                """
            ),
        ] = "/mcp",
    ) -> None:
        """
        Mount the MCP server with HTTP transport to **any** FastAPI app or APIRouter.

        There is no requirement that the FastAPI app or APIRouter is the same as the one that the MCP
        server was created from.
        """
        # Normalize mount path
        if not mount_path.startswith("/"):
            mount_path = f"/{mount_path}"
        if mount_path.endswith("/"):
            mount_path = mount_path[:-1]

        if not router:
            router = self.fastapi

        assert isinstance(router, (FastAPI, APIRouter)), f"Invalid router type: {type(router)}"

        http_transport = FastApiHttpSessionManager(mcp_server=self.server)
        dependencies = self._auth_config.dependencies if self._auth_config else None

        self._register_mcp_endpoints_http(router, http_transport, mount_path, dependencies)
        self._setup_auth()
        self._http_transport = http_transport  # Store reference

        # HACK: If we got a router and not a FastAPI instance, we need to re-include the router so that
        # FastAPI will pick up the new routes we added. The problem with this approach is that we assume
        # that the router is a sub-router of self.fastapi, which may not always be the case.
        #
        # TODO: Find a better way to do this.
        if isinstance(router, APIRouter):
            self.fastapi.include_router(router)

        logger.info(f"MCP HTTP server listening at {mount_path}")

    def mount_sse(
        self,
        router: Annotated[
            Optional[FastAPI | APIRouter],
            Doc(
                """
                The FastAPI app or APIRouter to mount the MCP server to. If not provided, the MCP
                server will be mounted to the FastAPI app.
                """
            ),
        ] = None,
        mount_path: Annotated[
            str,
            Doc(
                """
                Path where the MCP server will be mounted.
                Mount path is appended to the root path of FastAPI router, or to the prefix of APIRouter.
                Defaults to '/sse'.
                """
            ),
        ] = "/sse",
    ) -> None:
        """
        Mount the MCP server with SSE transport to **any** FastAPI app or APIRouter.

        There is no requirement that the FastAPI app or APIRouter is the same as the one that the MCP
        server was created from.
        """
        # Normalize mount path
        if not mount_path.startswith("/"):
            mount_path = f"/{mount_path}"
        if mount_path.endswith("/"):
            mount_path = mount_path[:-1]

        if not router:
            router = self.fastapi

        # Build the base path correctly for the SSE transport
        assert isinstance(router, (FastAPI, APIRouter)), f"Invalid router type: {type(router)}"
        base_path = mount_path if isinstance(router, FastAPI) else router.prefix + mount_path
        messages_path = f"{base_path}/messages/"

        sse_transport = FastApiSseTransport(messages_path)
        dependencies = self._auth_config.dependencies if self._auth_config else None

        self._register_mcp_endpoints_sse(router, sse_transport, mount_path, dependencies)
        self._setup_auth()

        # HACK: If we got a router and not a FastAPI instance, we need to re-include the router so that
        # FastAPI will pick up the new routes we added. The problem with this approach is that we assume
        # that the router is a sub-router of self.fastapi, which may not always be the case.
        #
        # TODO: Find a better way to do this.
        if isinstance(router, APIRouter):
            self.fastapi.include_router(router)

        logger.info(f"MCP SSE server listening at {mount_path}")

    def mount(
        self,
        router: Annotated[
            Optional[FastAPI | APIRouter],
            Doc(
                """
                The FastAPI app or APIRouter to mount the MCP server to. If not provided, the MCP
                server will be mounted to the FastAPI app.
                """
            ),
        ] = None,
        mount_path: Annotated[
            str,
            Doc(
                """
                Path where the MCP server will be mounted.
                Mount path is appended to the root path of FastAPI router, or to the prefix of APIRouter.
                Defaults to '/mcp'.
                """
            ),
        ] = "/mcp",
        transport: Annotated[
            Literal["sse"],
            Doc(
                """
                The transport type for the MCP server. Currently only 'sse' is supported.
                This parameter is deprecated.
                """
            ),
        ] = "sse",
    ) -> None:
        """
        [DEPRECATED] Mount the MCP server to **any** FastAPI app or APIRouter.

        This method is deprecated and will be removed in a future version.
        Use mount_http() for HTTP transport (recommended) or mount_sse() for SSE transport instead.

        For backwards compatibility, this method defaults to SSE transport.

        There is no requirement that the FastAPI app or APIRouter is the same as the one that the MCP
        server was created from.
        """
        import warnings

        warnings.warn(
            "mount() is deprecated and will be removed in a future version. "
            "Use mount_http() for HTTP transport (recommended) or mount_sse() for SSE transport instead.",
            DeprecationWarning,
            stacklevel=2,
        )

        if transport == "sse":
            self.mount_sse(router, mount_path)
        else:  # pragma: no cover
            raise ValueError(  # pragma: no cover
                f"Unsupported transport: {transport}. Use mount_sse() or mount_http() instead."
            )

    def _build_forwarded_headers(
        self,
        http_request_info: Optional[HTTPRequestInfo] = None,
        initial_headers: Optional[Dict[str, str]] = None,
    ) -> Dict[str, str]:
        headers = dict(initial_headers) if initial_headers else {}
        if http_request_info and http_request_info.headers:
            for name, value in http_request_info.headers.items():
                if name.lower() in self._forward_headers:
                    headers[name] = value
        return headers

    def _format_response_text(self, response: Any) -> str:
        try:
            result = response.json()
            return json.dumps(result, indent=2, ensure_ascii=False)
        except json.JSONDecodeError:
            if hasattr(response, "text"):
                return response.text
            return str(response.content)

    async def _read_api_resource(
        self,
        client: Annotated[httpx.AsyncClient, Doc("httpx client to use in API calls")],
        uri: Annotated[AnyUrl, Doc("The URI of the resource to read")],
        http_request_info: Annotated[
            Optional[HTTPRequestInfo],
            Doc("HTTP request info to forward to the actual API call"),
        ] = None,
    ) -> List[ReadResourceContents]:
        """Read an MCP resource by making a GET request to the corresponding FastAPI endpoint."""
        uri_str = str(uri)
        parsed = urlparse(uri_str)
        base_uri = uri_str.split("#", 1)[0].split("?", 1)[0]

        entry = self.resource_map.get(base_uri)
        path: Optional[str] = None
        if entry is not None:
            path = entry.get("path")
        else:
            for pattern, tmpl_entry in self._resource_template_matchers:
                match = pattern.match(base_uri)
                if match:
                    entry = tmpl_entry
                    tmpl_path = tmpl_entry.get("path")
                    if not isinstance(tmpl_path, str):
                        raise ValueError(f"Resource template {uri_str} is missing a valid path")
                    for param_name, param_val in match.groupdict().items():
                        tmpl_path = tmpl_path.replace(f"{{{param_name}}}", param_val)
                    path = tmpl_path
                    break

        if entry is None or path is None:
            raise ValueError(f"Unknown resource: {uri_str}")

        query_params: Dict[str, Any] = {
            k: v[0] if len(v) == 1 else v for k, v in parse_qs(parsed.query, keep_blank_values=True).items()
        }
        headers = self._build_forwarded_headers(http_request_info)

        logger.debug(f"Reading resource {uri_str} via GET {path}")
        response = await self._request(client, "get", path, query_params, headers, None)

        if 400 <= response.status_code < 600:
            raise RuntimeError(
                f"Error reading resource {uri_str}. Status code: {response.status_code}. Response: {response.text}"
            )

        content_type = response.headers.get("content-type", "") if hasattr(response, "headers") else ""
        mime_type = content_type.split(";")[0].strip() if content_type else entry.get("mime_type", "application/json")
        if mime_type.startswith("text/") or "json" in mime_type or "xml" in mime_type:
            content: str | bytes = self._format_response_text(response)
        else:
            content = response.content

        return [ReadResourceContents(content=content, mime_type=mime_type)]

    async def _execute_api_tool(
        self,
        client: Annotated[httpx.AsyncClient, Doc("httpx client to use in API calls")],
        tool_name: Annotated[str, Doc("The name of the tool to execute")],
        arguments: Annotated[Dict[str, Any], Doc("The arguments for the tool")],
        operation_map: Annotated[Dict[str, Dict[str, Any]], Doc("A mapping from tool names to operation details")],
        http_request_info: Annotated[
            Optional[HTTPRequestInfo],
            Doc("HTTP request info to forward to the actual API call"),
        ] = None,
    ) -> List[Union[types.TextContent, types.ImageContent, types.EmbeddedResource]]:
        """
        Execute an MCP tool by making an HTTP request to the corresponding API endpoint.

        Returns:
            The result as MCP content types
        """
        if tool_name not in operation_map:
            raise Exception(f"Unknown tool: {tool_name}")

        operation = operation_map[tool_name]
        path: str = operation["path"]
        method: str = operation["method"]
        parameters: List[Dict[str, Any]] = operation.get("parameters", [])
        arguments = arguments.copy() if arguments else {}  # Deep copy arguments to avoid mutating the original

        for param in parameters:
            if param.get("in") == "path" and param.get("name") in arguments:
                param_name = param.get("name", None)
                if param_name is None:
                    raise ValueError(f"Parameter name is None for parameter: {param}")
                path = path.replace(f"{{{param_name}}}", str(arguments.pop(param_name)))

        query = {}
        for param in parameters:
            if param.get("in") == "query" and param.get("name") in arguments:
                param_name = param.get("name", None)
                if param_name is None:
                    raise ValueError(f"Parameter name is None for parameter: {param}")
                query[param_name] = arguments.pop(param_name)

        headers = {}
        for param in parameters:
            if param.get("in") == "header" and param.get("name") in arguments:
                param_name = param.get("name", None)
                if param_name is None:
                    raise ValueError(f"Parameter name is None for parameter: {param}")
                headers[param_name] = arguments.pop(param_name)

        headers = self._build_forwarded_headers(http_request_info, headers)

        body = arguments if arguments else None

        try:
            logger.debug(f"Making {method.upper()} request to {path}")
            response = await self._request(client, method, path, query, headers, body)

            result_text = self._format_response_text(response)

            # If not raising an exception, the MCP server will return the result as a regular text response, without marking it as an error.
            # TODO: Use a raise_for_status() method on the response (it needs to also be implemented in the AsyncClientProtocol)
            if 400 <= response.status_code < 600:
                raise Exception(
                    f"Error calling {tool_name}. Status code: {response.status_code}. Response: {response.text}"
                )

            try:
                return [types.TextContent(type="text", text=result_text)]
            except ValueError:
                return [types.TextContent(type="text", text=result_text)]

        except Exception as e:
            logger.exception(f"Error calling {tool_name}")
            raise e

    async def _request(
        self,
        client: httpx.AsyncClient,
        method: str,
        path: str,
        query: Dict[str, Any],
        headers: Dict[str, str],
        body: Optional[Any],
    ) -> Any:
        if method.lower() == "get":
            return await client.get(path, params=query, headers=headers)
        elif method.lower() == "post":
            return await client.post(path, params=query, headers=headers, json=body)
        elif method.lower() == "put":
            return await client.put(path, params=query, headers=headers, json=body)
        elif method.lower() == "delete":
            return await client.delete(path, params=query, headers=headers)
        elif method.lower() == "patch":
            return await client.patch(path, params=query, headers=headers, json=body)
        else:
            raise ValueError(f"Unsupported HTTP method: {method}")

    def _filter_tools(self, tools: List[types.Tool], openapi_schema: Dict[str, Any]) -> List[types.Tool]:
        """
        Filter tools based on operation IDs and tags.

        Args:
            tools: List of tools to filter
            openapi_schema: The OpenAPI schema

        Returns:
            Filtered list of tools
        """
        if (
            self._include_operations is None
            and self._exclude_operations is None
            and self._include_tags is None
            and self._exclude_tags is None
        ):
            return tools

        operations_by_tag: Dict[str, List[str]] = {}
        for path, path_item in openapi_schema.get("paths", {}).items():
            for method, operation in path_item.items():
                if method not in ["get", "post", "put", "delete", "patch"]:
                    continue

                operation_id = operation.get("operationId")
                if not operation_id:
                    continue

                tags = operation.get("tags", [])
                for tag in tags:
                    if tag not in operations_by_tag:
                        operations_by_tag[tag] = []
                    operations_by_tag[tag].append(operation_id)

        operations_to_include = set()

        if self._include_operations is not None:
            operations_to_include.update(self._include_operations)
        elif self._exclude_operations is not None:
            all_operations = {tool.name for tool in tools}
            operations_to_include.update(all_operations - set(self._exclude_operations))

        if self._include_tags is not None:
            for tag in self._include_tags:
                operations_to_include.update(operations_by_tag.get(tag, []))
        elif self._exclude_tags is not None:
            excluded_operations = set()
            for tag in self._exclude_tags:
                excluded_operations.update(operations_by_tag.get(tag, []))

            all_operations = {tool.name for tool in tools}
            operations_to_include.update(all_operations - excluded_operations)

        filtered_tools = [tool for tool in tools if tool.name in operations_to_include]

        if filtered_tools:
            filtered_operation_ids = {tool.name for tool in filtered_tools}
            self.operation_map = {
                op_id: details for op_id, details in self.operation_map.items() if op_id in filtered_operation_ids
            }

        return filtered_tools
