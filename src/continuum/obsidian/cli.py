"""Obsidian 视图的命令行入口。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from ..tasks import TaskStoreError
from .home import (
    InvalidScopeError,
    TaskHomeError,
    default_vault_dir,
    generate_task_home,
)
from .styles import write_css_snippet


def default_task_database_path() -> Path:
    """返回与任务 CLI 一致的任务数据库默认路径。"""

    configured = os.environ.get("CONTINUUM_TASK_DB")
    if configured:
        return Path(configured)
    data_dir = os.environ.get("CONTINUUM_DATA_DIR")
    if data_dir:
        return Path(data_dir) / "tasks.db"
    return Path.home() / ".continuum" / "tasks.db"


def default_generated_dir() -> Path:
    """返回仓库外的 Obsidian 生成目录默认值。"""

    return default_vault_dir()


def default_handwritten_dir() -> Path | None:
    """返回显式配置的手写目录；未配置时不做任何路径推断。"""

    configured = os.environ.get("CONTINUUM_OBSIDIAN_HANDWRITTEN_DIR")
    return Path(configured) if configured else None


def default_repository_root() -> Path | None:
    """返回显式配置的源码仓库根目录。"""

    configured = os.environ.get("CONTINUUM_REPOSITORY_ROOT")
    return Path(configured) if configured else None


def default_memory_database_path() -> Path:
    """返回语义记忆库默认路径。"""

    configured = os.environ.get("CONTINUUM_MEMORY_DB")
    if configured:
        return Path(configured)
    data_dir = os.environ.get("CONTINUUM_DATA_DIR")
    if data_dir:
        return Path(data_dir) / "memory.db"
    return Path.home() / ".continuum" / "memory.db"


def add_obsidian_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    """向主 CLI 注册 Obsidian 子命令。"""

    obsidian = subparsers.add_parser("obsidian", help="生成可重建的 Obsidian 任务视图。")
    commands = obsidian.add_subparsers(dest="obsidian_command", required=True)
    task_home = commands.add_parser("task-home", help="生成任务首页、项目快照和任务详情页。")
    task_home.add_argument(
        "--db",
        type=Path,
        default=default_task_database_path(),
        help="任务数据库路径。默认读取 CONTINUUM_TASK_DB，其次是 CONTINUUM_DATA_DIR/tasks.db，最后使用 ~/.continuum/tasks.db。",
    )
    task_home.add_argument(
        "--generated-dir",
        "--vault",
        dest="generated_dir",
        type=Path,
        default=default_generated_dir(),
        help="生成文件唯一写入目录。默认读取 CONTINUUM_OBSIDIAN_GENERATED_DIR，其次兼容 CONTINUUM_OBSIDIAN_DIR，最后使用 CONTINUUM_DATA_DIR/obsidian 或 ~/.continuum/obsidian。",
    )
    task_home.add_argument(
        "--handwritten-dir",
        type=Path,
        default=default_handwritten_dir(),
        help="人工手写目录，仅用于检查与 generated_dir 互不包含，生成器不会创建或写入该目录。",
    )
    task_home.add_argument(
        "--repository-root",
        type=Path,
        default=default_repository_root(),
        help="源码仓库根目录。generated_dir 不能与它重合、位于其中或包含它；默认同时保护当前 Continuum 源码仓库。",
    )
    task_home.add_argument(
        "--memory-db",
        type=Path,
        default=default_memory_database_path(),
        help="语义记忆数据库路径。数据库存在时生成记忆卡片和审核队列，不存在时跳过这些视图。",
    )
    task_home.add_argument(
        "--project-id",
        action="append",
        default=[],
        dest="project_ids",
        help="允许导出的 project_id，可重复指定。未指定白名单且未使用 --scope all 时默认不导出任何项目。",
    )
    task_home.add_argument(
        "--scope",
        action="append",
        default=[],
        help="项目 scope：可重复指定 project:<project_id>、逗号分隔的 project_id，或用 all 显式授权全部项目。",
    )
    task_home.add_argument(
        "--all-projects",
        action="store_true",
        help="显式授权导出任务库中的全部项目。",
    )
    task_home.add_argument("--dry-run", action="store_true", help="只校验并预览，不写入或删除文件。")
    task_home.add_argument("--json", action="store_true", help="以 JSON 输出生成报告。")
    task_home.add_argument(
        "--generated-at",
        metavar="ISO8601",
        help="指定生成时间；默认取允许导出的最新任务 updated_at，空快照使用固定的 epoch，保证重复生成稳定。",
    )
    task_home.add_argument(
        "--timezone",
        help="展示用本地时区（默认读取 CONTINUUM_DISPLAY_TIMEZONE 或本机时区，如 Asia/Shanghai、+08:00、UTC）。",
    )

    css = commands.add_parser("css", help="生成 Linear 极简指挥官风格的 Obsidian CSS Snippet。")
    css.add_argument(
        "--snippet-path",
        type=Path,
        required=True,
        help="CSS 文件写入路径（例如 <Vault>/.obsidian/snippets/continuum-linear.css）。",
    )
    css.add_argument(
        "--repository-root",
        type=Path,
        default=default_repository_root(),
        help="源码仓库根目录保护边界。",
    )
    css.add_argument(
        "--enable",
        action="store_true",
        help="若目标位于 .obsidian/snippets/ 下，自动在 appearance.json 中启用该 CSS Snippet。",
    )
    css.add_argument("--dry-run", action="store_true", help="只校验并预览，不写入文件。")
    css.add_argument("--json", action="store_true", help="以 JSON 输出结果。")
    return task_home


def run_obsidian_command(arguments: argparse.Namespace) -> int:
    """执行 Obsidian 子命令并返回稳定退出码。"""

    if arguments.obsidian_command == "css":
        try:
            result = write_css_snippet(
                arguments.snippet_path,
                repository_root=arguments.repository_root,
                enable=arguments.enable,
                dry_run=arguments.dry_run,
            )
        except ValueError as error:
            print(f"错误: {error}", file=sys.stderr)
            return 2
        except OSError as error:
            print(f"错误: 无法写入 CSS Snippet: {error}", file=sys.stderr)
            return 1
        if arguments.json:
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            return 0
        state = "预览" if result["dry_run"] else "已生成"
        print(f"{state} CSS Snippet: {result['snippet_path']}（已启用: {result['enabled']}）")
        return 0

    if arguments.obsidian_command != "task-home":
        print("错误: 未知的 Obsidian 子命令", file=sys.stderr)
        return 2
    try:
        project_ids, scope = _resolve_cli_scope(arguments)
        report = generate_task_home(
            arguments.db,
            arguments.generated_dir,
            handwritten_dir=arguments.handwritten_dir,
            repository_root=arguments.repository_root,
            memory_database=arguments.memory_db,
            project_ids=project_ids,
            scope=scope,
            generated_at=arguments.generated_at,
            display_timezone=getattr(arguments, "timezone", None),
            dry_run=arguments.dry_run,
        )
    except (TaskHomeError, TaskStoreError, ValueError) as error:
        print(f"错误: {error}", file=sys.stderr)
        return 2
    except OSError as error:
        print(f"错误: 无法写入任务视图: {error}", file=sys.stderr)
        return 1
    if arguments.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, sort_keys=True))
        return 0
    scope_text = _scope_text(report.scope)
    if report.dry_run:
        state = "将变更" if report.changed else "无需变更"
        print(
            f"预览: {state}任务视图 {report.home_path}"
            f"（{report.project_count} 个项目，{report.task_count} 个任务，scope={scope_text}）"
        )
        return 0
    print(
        f"已生成任务视图: {report.home_path}"
        f"（{report.project_count} 个项目，{report.task_count} 个任务，"
        f"写入 {report.written_files} 个文件，移除 {report.removed_files} 个过期文件，scope={scope_text}）"
    )
    return 0


def _resolve_cli_scope(arguments: argparse.Namespace) -> tuple[list[str] | None, str | None]:
    explicit_all = bool(arguments.all_projects)
    project_ids = list(arguments.project_ids)
    for token in arguments.scope:
        pieces = [piece.strip() for piece in token.split(",") if piece.strip()]
        if not pieces:
            raise InvalidScopeError("scope 不能为空")
        for piece in pieces:
            if piece.casefold() in {"all", "*"}:
                explicit_all = True
                continue
            if piece.casefold().startswith("project:"):
                piece = piece[len("project:") :].strip()
            if not piece:
                raise InvalidScopeError("project scope 缺少 project_id")
            project_ids.append(piece)
    if explicit_all and project_ids:
        raise InvalidScopeError("全部项目 scope 不能与 project_id 白名单同时使用")
    if explicit_all:
        return None, "all"
    return (project_ids or None), None


def _scope_text(scope: dict[str, object]) -> str:
    mode = str(scope.get("mode", "project_allowlist"))
    values = scope.get("project_ids", [])
    project_ids = [str(value) for value in values] if isinstance(values, list) else []
    if mode == "all":
        return "all(" + (", ".join(project_ids) if project_ids else "无匹配项目") + ")"
    return "project_allowlist(" + (", ".join(project_ids) if project_ids else "空") + ")"
