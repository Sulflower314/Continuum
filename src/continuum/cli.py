"""Continuum 命令行入口。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Sequence

from . import __version__
from .tasks import TaskStore, TaskStatus, TaskStoreError


def build_parser() -> argparse.ArgumentParser:
    """创建基础命令行解析器。"""
    parser = argparse.ArgumentParser(
        prog="ctm",
        description="Continuum，连接跨 AI 工作连续性与个人时间线连续性。",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
        help="显示版本并退出。",
    )
    task_parser = parser.add_subparsers(dest="command")
    task = task_parser.add_parser("task", help="管理任务状态和接续事件。")
    task.add_argument(
        "--db",
        type=Path,
        default=_default_task_database(),
        help="任务数据库路径。默认读取 CONTINUUM_TASK_DB，其次是 CONTINUUM_DATA_DIR/tasks.db，最后使用用户目录下的 .continuum/tasks.db。",
    )
    task.add_argument("--json", action="store_true", help="以 JSON 输出结果。")
    task_commands = task.add_subparsers(dest="task_command", required=True)

    create = task_commands.add_parser("create", help="创建任务。")
    create.add_argument("task_id")
    create.add_argument("--project-id", required=True)
    create.add_argument("--goal", required=True)
    create.add_argument("--actor", required=True)
    create.add_argument("--next-action")
    create.add_argument("--owner")
    create.add_argument("--evidence-ref", action="append", default=[])

    get = task_commands.add_parser("get", help="查看任务。")
    get.add_argument("task_id")

    listing = task_commands.add_parser("list", help="列出任务。")
    listing.add_argument("--project-id")
    listing.add_argument("--status", choices=[status.value for status in TaskStatus])
    listing.add_argument("--limit", type=int, default=100)

    events = task_commands.add_parser("events", help="查看任务事件。")
    events.add_argument("task_id")
    events.add_argument("--after-revision", type=int, default=0)
    events.add_argument("--limit", type=int, default=100)

    handoff = task_commands.add_parser("handoff", help="获取任务接续快照。")
    handoff.add_argument("task_id")
    handoff.add_argument("--recent-limit", type=int, default=20)

    update = task_commands.add_parser("update", help="更新任务字段。")
    update.add_argument("task_id")
    update.add_argument("--expected-revision", type=int, required=True)
    update.add_argument("--actor", required=True)
    update.add_argument("--goal")
    update.add_argument("--next-action")
    update.add_argument("--blocker")
    update.add_argument("--owner")
    update.add_argument("--reason")
    update.add_argument("--evidence-ref", action="append", default=[])

    transition = task_commands.add_parser("transition", help="转换任务状态。")
    transition.add_argument("task_id")
    transition.add_argument("to_status", choices=[status.value for status in TaskStatus])
    transition.add_argument("--expected-revision", type=int, required=True)
    transition.add_argument("--actor", required=True)
    transition.add_argument("--reason")
    transition.add_argument("--verification")
    transition.add_argument("--user-confirmed", action="store_true")
    transition.add_argument("--next-action")
    transition.add_argument("--evidence-ref", action="append", default=[])

    reopen = task_commands.add_parser("reopen", help="显式重开终态任务。")
    reopen.add_argument("task_id")
    reopen.add_argument("--expected-revision", type=int, required=True)
    reopen.add_argument("--actor", required=True)
    reopen.add_argument("--reason", required=True)
    reopen.add_argument("--evidence-ref", action="append", default=[])
    gateway = task_parser.add_parser("gateway", help="启动本地任务网关。")
    gateway.add_argument("--db", type=Path, default=_default_task_database(), help="任务数据库路径。")
    transports = gateway.add_subparsers(dest="transport", required=True)
    mcp = transports.add_parser("mcp", help="通过 stdio 提供 MCP 任务工具。")
    mcp.add_argument("--actor", required=True, help="记录在任务事件里的调用者。")
    mcp.add_argument("--project-id", required=True, help="此实例可访问的项目。")
    mcp.add_argument("--allow-write", action="store_true", help="授权此实例修改任务。")
    http = transports.add_parser("http", help="在 127.0.0.1 上提供 JSON 任务接口。")
    http.add_argument("--callers", type=Path, required=True, help="调用者及其令牌环境变量的 JSON 配置。")
    http.add_argument("--port", type=int, default=8765, help="本机端口，0 表示自动分配。")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """解析命令行参数并返回进程退出码。"""
    arguments = build_parser().parse_args(argv)
    if arguments.command == "task":
        return _run_task_command(arguments)
    if arguments.command == "gateway":
        from .gateway.command import run_gateway

        return run_gateway(arguments)
    return 0


def _default_task_database() -> Path:
    configured = os.environ.get("CONTINUUM_TASK_DB")
    if configured:
        return Path(configured)
    data_dir = os.environ.get("CONTINUUM_DATA_DIR")
    if data_dir:
        return Path(data_dir) / "tasks.db"
    return Path.home() / ".continuum" / "tasks.db"


def _run_task_command(arguments: argparse.Namespace) -> int:
    try:
        with TaskStore(arguments.db) as store:
            if arguments.task_command == "create":
                result = store.create_task(
                    arguments.task_id,
                    arguments.project_id,
                    arguments.goal,
                    actor=arguments.actor,
                    next_action=arguments.next_action,
                    owner=arguments.owner,
                    evidence_refs=arguments.evidence_ref,
                ).to_dict()
            elif arguments.task_command == "get":
                result = store.get_task(arguments.task_id).to_dict()
            elif arguments.task_command == "list":
                result = [
                    task.to_dict()
                    for task in store.list_tasks(
                        project_id=arguments.project_id,
                        status=arguments.status,
                        limit=arguments.limit,
                    )
                ]
            elif arguments.task_command == "events":
                result = [
                    event.to_dict()
                    for event in store.list_events(
                        arguments.task_id,
                        after_revision=arguments.after_revision,
                        limit=arguments.limit,
                    )
                ]
            elif arguments.task_command == "handoff":
                result = store.get_handoff(arguments.task_id, recent_limit=arguments.recent_limit).to_dict()
            elif arguments.task_command == "update":
                update_values = {
                    field: value
                    for field, value in {
                        "goal": arguments.goal,
                        "next_action": arguments.next_action,
                        "blocker": arguments.blocker,
                        "owner": arguments.owner,
                    }.items()
                    if value is not None
                }
                result = store.update_task(
                    arguments.task_id,
                    expected_revision=arguments.expected_revision,
                    actor=arguments.actor,
                    reason=arguments.reason,
                    evidence_refs=arguments.evidence_ref,
                    **update_values,
                ).to_dict()
            elif arguments.task_command == "transition":
                result = store.transition_task(
                    arguments.task_id,
                    arguments.to_status,
                    expected_revision=arguments.expected_revision,
                    actor=arguments.actor,
                    reason=arguments.reason,
                    verification=arguments.verification,
                    user_confirmed=arguments.user_confirmed,
                    evidence_refs=arguments.evidence_ref,
                    **(
                        {"next_action": arguments.next_action}
                        if arguments.next_action is not None
                        else {}
                    ),
                ).to_dict()
            else:
                result = store.reopen_task(
                    arguments.task_id,
                    expected_revision=arguments.expected_revision,
                    actor=arguments.actor,
                    reason=arguments.reason,
                    evidence_refs=arguments.evidence_ref,
                ).to_dict()
    except TaskStoreError as error:
        print(f"错误: {error}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
