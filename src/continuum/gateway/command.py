"""本地网关的命令行入口。"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys


def run_gateway(arguments: argparse.Namespace) -> int:
    try:
        from ..memory.backend import HindsightMemoryBackend
        from .service import Principal, TaskGateway

        evidence_database = arguments.evidence_db
        memory_database = arguments.memory_db
        hindsight_url = arguments.hindsight_url or os.environ.get("CONTINUUM_HINDSIGHT_URL")
        backend = HindsightMemoryBackend(hindsight_url) if hindsight_url else None
        gateway = TaskGateway(
            arguments.db, evidence_database=evidence_database, memory_database=memory_database, memory_backend=backend,
        )
        if arguments.transport == "mcp":
            from .mcp_server import serve_mcp

            principal = Principal(
                actor=arguments.actor, project_id=arguments.project_id, can_write=arguments.allow_write,
                read_all_projects=arguments.read_all_projects,
                can_read_memory=arguments.allow_memory, can_read_restricted=arguments.allow_restricted,
                allowed_memory_scopes=arguments.memory_scope, allowed_purposes=arguments.memory_purpose,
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
