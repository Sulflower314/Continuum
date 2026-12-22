"""通过官方 MCP SDK 提供 stdio 任务工具。"""

import json

from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server

from .. import __version__
from .service import OPERATIONS, GatewayError, Principal, TaskGateway


async def serve_mcp(gateway: TaskGateway, principal: Principal) -> None:
    server = Server("continuum-tasks", version=__version__)

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return [
            types.Tool(
                name=name, description=op.description, inputSchema=op.schema.model_json_schema(),
                annotations=types.ToolAnnotations(readOnlyHint=not op.writes),
            )
            for name, op in OPERATIONS.items()
            if principal.can_write or not op.writes
        ]

    @server.call_tool(validate_input=False)
    async def call_tool(name: str, arguments: dict) -> types.CallToolResult:
        try:
            payload = {"result": gateway.call(principal, name, arguments)}
        except GatewayError as error:
            payload = {"error": error.payload}
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))],
            structuredContent=payload,
            isError="error" in payload,
        )

    async with stdio_server() as (reader, writer):
        await server.run(reader, writer, server.create_initialization_options())
