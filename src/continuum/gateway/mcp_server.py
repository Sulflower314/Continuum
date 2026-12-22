"""通过官方 MCP SDK 提供 stdio 任务工具。"""

import asyncio
import json

from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.shared.exceptions import McpError

from .. import __version__
from .service import GatewayError, Principal, TaskGateway


async def serve_mcp(gateway: TaskGateway, principal: Principal) -> None:
    server = Server("continuum-tasks", version=__version__)

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        operations = gateway.operations_for(principal)
        return [
            types.Tool(
                name=name, description=op.description, inputSchema=op.schema.model_json_schema(),
                annotations=types.ToolAnnotations(readOnlyHint=not op.writes),
            )
            for name, op in operations.items()
            if principal.can_write or not op.writes
        ]

    async def call_tool(request: types.CallToolRequest) -> types.ServerResult:
        name = request.params.name
        if name not in gateway.operations_for(principal):
            raise McpError(types.ErrorData(code=types.INVALID_PARAMS, message="Unknown task tool."))
        try:
            result = await asyncio.to_thread(gateway.call, principal, name, request.params.arguments or {})
            payload = {"result": result}
        except GatewayError as error:
            payload = {"error": error.payload}
        return types.ServerResult(types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
            structuredContent=payload,
            isError="error" in payload,
        ))

    # 通用工具装饰器把异常包进工具结果。直接注册以保留 JSON-RPC 协议错误。
    server.request_handlers[types.CallToolRequest] = call_tool

    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())
