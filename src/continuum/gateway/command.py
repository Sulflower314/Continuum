"""本地网关的命令行入口。"""

from __future__ import annotations

import argparse
import asyncio
import sys


def run_gateway(arguments: argparse.Namespace) -> int:
    try:
        from .service import Principal, TaskGateway

        gateway = TaskGateway(arguments.db)
        if arguments.transport == "mcp":
            from .mcp_server import serve_mcp

            principal = Principal(
                actor=arguments.actor, project_id=arguments.project_id, can_write=arguments.allow_write,
            )
            asyncio.run(serve_mcp(gateway, principal))
        else:
            from .http_server import TaskHTTPServer, load_callers

            callers = load_callers(arguments.callers)
            with TaskHTTPServer(arguments.port, gateway, callers) as server:
                host, port = server.server_address
                print(f"Continuum HTTP listening on http://{host}:{port}", file=sys.stderr, flush=True)
                server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except ModuleNotFoundError as exc:
        if exc.name not in {"mcp", "pydantic"}:
            raise
        print('安装本地网关依赖后重试。运行 python -m pip install ".[gateway]"', file=sys.stderr)
        return 2
    except (ValueError, OSError):
        print("无法启动本地任务网关，请检查身份配置、数据库路径及端口。", file=sys.stderr)
        return 2
    return 0
