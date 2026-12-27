"""Continuum 命令行入口。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Sequence

from . import __version__
from .tasks import TaskStore, TaskStatus, TaskStoreError
from .evidence.models import ImportReport
from .sessions.discovery import SUPPORTED_SOURCES, import_session_files, normalize_source
from .sessions.coverage import default_coverage_report
from .memory import MemoryStatus, MemoryStore
from .memory.backend import DisabledMemoryBackend, HindsightMemoryBackend
from .memory.queue import ExtractionQueue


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
    gateway.add_argument("--evidence-db", type=Path, help="只读证据数据库路径，启用记忆网关。")
    gateway.add_argument("--memory-db", type=Path, help="语义记忆数据库路径，启用记忆网关。")
    gateway.add_argument("--hindsight-url", help="Hindsight 本地服务地址，未设置时语义后端保持关闭。")
    transports = gateway.add_subparsers(dest="transport", required=True)
    mcp = transports.add_parser("mcp", help="通过 stdio 提供 MCP 任务工具。")
    mcp.add_argument("--actor", required=True, help="记录在任务事件里的调用者。")
    mcp.add_argument("--project-id", required=True, help="此实例的主项目。")
    mcp.add_argument("--read-all-projects", action="store_true", help="授权查看整个任务库。")
    mcp.add_argument("--allow-write", action="store_true", help="授权此实例修改主项目的任务。")
    mcp.add_argument("--allow-memory", action="store_true", help="授权此实例读取语义记忆。")
    mcp.add_argument("--memory-scope", action="append", default=[], help="授权的记忆 scope，可重复指定。")
    mcp.add_argument("--memory-purpose", action="append", default=[], help="授权的召回用途，可重复指定。")
    mcp.add_argument("--allow-restricted", action="store_true", help="允许读取受限记忆。")
    http = transports.add_parser("http", help="在 127.0.0.1 上提供 JSON 任务接口。")
    http.add_argument("--callers", type=Path, required=True, help="调用者及其令牌环境变量的 JSON 配置。")
    http.add_argument("--port", type=int, default=8765, help="本机端口，0 表示自动分配。")
    sessions = task_parser.add_parser("sessions", help="发现和导入本地 Agent 会话。")
    session_commands = sessions.add_subparsers(dest="sessions_command")
    session_import = session_commands.add_parser("import", help="导入本地 AI 会话。")
    session_import.add_argument(
        "--source",
        choices=("all", "claude", "claude_code", *SUPPORTED_SOURCES),
        default="all",
        help="会话来源，默认导入 Codex 和 Claude Code。",
    )
    session_import.add_argument(
        "--root",
        action="append",
        type=Path,
        help="覆盖默认会话根目录，可重复指定。",
    )
    session_import.add_argument(
        "--account",
        default=os.environ.get("CONTINUUM_ACCOUNT", "local"),
        help="写入证据层的账号别名。",
    )
    session_import.add_argument(
        "--data-dir",
        type=Path,
        help="数据目录，默认使用 CONTINUUM_DATA_DIR 或用户目录下的 .continuum。",
    )
    session_import.add_argument("--database", type=Path, help="覆盖证据 SQLite 文件路径。")
    session_import.add_argument("--archive-dir", type=Path, help="覆盖原始证据档案目录。")
    session_import.add_argument("--dry-run", action="store_true", help="只解析和统计，不写入数据库或档案。")
    session_import.add_argument("--json", action="store_true", help="以 JSON 输出统计结果。")
    coverage = session_commands.add_parser("coverage", help="输出会话来源覆盖报告。")
    coverage.add_argument("--json", action="store_true", help="以 JSON 输出覆盖报告。")
    memory = task_parser.add_parser("memory", help="管理候选语义记忆和审核状态。")
    memory.add_argument("--db", type=Path, default=_default_memory_database(), help="语义记忆数据库路径。")
    memory.add_argument("--json", action="store_true", help="以 JSON 输出结果。")
    memory_commands = memory.add_subparsers(dest="memory_command", required=True)
    enqueue = memory_commands.add_parser("enqueue", help="加入一条待审核的结构化候选记忆。")
    for name in ("content", "subject", "predicate", "value", "kind", "scope", "sensitivity"):
        enqueue.add_argument(f"--{name}", required=True)
    enqueue.add_argument("--confidence", type=float, default=0.5)
    enqueue.add_argument("--valid-from")
    enqueue.add_argument("--valid-to")
    enqueue.add_argument("--evidence-id", action="append", required=True)
    enqueue.add_argument("--evidence-version", action="append", type=int, required=True)
    enqueue.add_argument("--source-role", default="user")
    listing_memory = memory_commands.add_parser("list", help="列出语义记忆。")
    listing_memory.add_argument("--status", choices=[status.value for status in MemoryStatus])
    review = memory_commands.add_parser("review", help="审核、冲突标记或撤回记忆。")
    review.add_argument("memory_id")
    review.add_argument("--action", choices=("approve", "reject", "dispute", "retract", "supersede"), required=True)
    review.add_argument("--expected-revision", type=int, required=True)
    review.add_argument("--actor", required=True)
    review.add_argument("--reason", required=True)
    correct = memory_commands.add_parser("correct", help="修正记忆并生成待审核的新版本。")
    correct.add_argument("memory_id")
    correct.add_argument("--content", required=True)
    correct.add_argument("--value", required=True)
    correct.add_argument("--expected-revision", type=int, required=True)
    correct.add_argument("--actor", required=True)
    correct.add_argument("--reason", required=True)
    correct.add_argument("--valid-from")
    correct.add_argument("--valid-to")
    work = memory_commands.add_parser("work", help="处理提取队列并同步已审核记忆。")
    work.add_argument("--hindsight-url")
    work.add_argument("--limit", type=int, default=100)
    extract = memory_commands.add_parser("extract", help="从原始证据中自动提炼待审核候选记忆卡片（不自动批准）。")
    extract.add_argument("--evidence-db", type=Path, default=_default_evidence_database())
    extract.add_argument("--scope", action="append", default=[])
    extract.add_argument("--source")
    extract.add_argument("--mode", default="auto", choices=("auto", "llm", "rule"))
    extract.add_argument("--ai-command", help="外部 LLM 提取命令（默认自动探测本机 codex exec）。")
    extract.add_argument("--ai-base-url", help="通用 OpenAI 兼容接口地址。")
    extract.add_argument("--ai-model", help="通用 OpenAI 兼容模型名。")
    extract.add_argument("--ai-api-key-env", default="CONTINUUM_AI_API_KEY", help="API Key 环境变量名。")
    extract.add_argument("--limit", type=int, default=50, help="最多扫描的用户消息条数。")
    extract.add_argument("--batch-size", type=int, default=10, help="每批送入 LLM 的消息条数。")
    extract.add_argument("--min-confidence", type=float, default=0.6)
    extract.add_argument("--dry-run", action="store_true", help="只预览提炼出的候选卡片，不写入记忆库。")

    from .obsidian.cli import add_obsidian_parser
    from .timeline.cli import add_timeline_parser
    from .maintenance_cli import add_maintenance_parser
    from .sync.cli import add_sync_parser

    add_obsidian_parser(task_parser)
    add_timeline_parser(task_parser)
    add_maintenance_parser(task_parser)
    add_sync_parser(task_parser)
    return parser


def _empty_report(dry_run: bool) -> ImportReport:
    return ImportReport(0, 0, 0, 0, 0, 0, 0, dry_run, None, None)


def _merge_reports(reports: list[ImportReport], *, dry_run: bool) -> ImportReport:
    times = [value for report in reports for value in (report.start_time, report.end_time) if value is not None]
    return ImportReport(
        files_seen=sum(report.files_seen for report in reports),
        sessions_seen=sum(report.sessions_seen for report in reports),
        messages_seen=sum(report.messages_seen for report in reports),
        messages_imported=sum(report.messages_imported for report in reports),
        duplicates=sum(report.duplicates for report in reports),
        unknown_time_count=sum(report.unknown_time_count for report in reports),
        failed_count=sum(report.failed_count for report in reports),
        dry_run=dry_run,
        start_time=min(times) if times else None,
        end_time=max(times) if times else None,
        unreadable_files=sum(report.unreadable_files for report in reports),
        unauthorized_files=sum(report.unauthorized_files for report in reports),
        parse_failed_lines=sum(report.parse_failed_lines for report in reports),
    )


def _run_session_import(args: argparse.Namespace) -> int:
    if args.source == "all":
        sources = ("codex", "claude-code")
    else:
        sources = (normalize_source(args.source),)
    if args.source == "chatgpt" and not args.root:
        print("请用 --root 指定 ChatGPT 导出的 ZIP 文件或解压目录。", file=sys.stderr)
        return 2
    data_dir = args.data_dir or Path(os.environ.get("CONTINUUM_DATA_DIR") or Path.home() / ".continuum")
    database = args.database or data_dir / "evidence.db"
    archive_dir = args.archive_dir or data_dir / "archive"
    reports: dict[str, ImportReport] = {}
    for source in sources:
        reports[source] = import_session_files(
            source,
            archive_dir,
            database,
            roots=args.root,
            account=args.account,
            dry_run=args.dry_run,
        )
    total = _merge_reports(list(reports.values()), dry_run=args.dry_run) if reports else _empty_report(args.dry_run)
    if args.json:
        print(json.dumps({"sources": {key: asdict(value) for key, value in reports.items()}, "total": asdict(total)}, ensure_ascii=False))
    else:
        print(
            f"会话导入完成：文件 {total.files_seen}，会话 {total.sessions_seen}，"
            f"消息 {total.messages_seen}，新增 {total.messages_imported}，重复 {total.duplicates}，"
            f"解析失败 {total.parse_failed_lines}，缺少消息时间 {total.unknown_time_count}，"
            f"不可读 {total.unreadable_files}，未授权 {total.unauthorized_files}。"
        )
    return 0


def _run_session_coverage(args: argparse.Namespace) -> int:
    report = default_coverage_report()
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False))
        return 0
    for entry in report.entries:
        print(f"{entry.status.value}\t{entry.source}\t{entry.evidence}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """解析命令行参数并返回进程退出码。"""
    arguments = build_parser().parse_args(argv)
    if arguments.command == "task":
        return _run_task_command(arguments)
    if arguments.command == "gateway":
        from .gateway.command import run_gateway

        return run_gateway(arguments)
    if arguments.command == "sessions" and arguments.sessions_command == "import":
        return _run_session_import(arguments)
    if arguments.command == "sessions" and arguments.sessions_command == "coverage":
        return _run_session_coverage(arguments)
    if arguments.command == "memory":
        return _run_memory_command(arguments)
    if arguments.command == "obsidian":
        from .obsidian.cli import run_obsidian_command

        return run_obsidian_command(arguments)
    if arguments.command == "timeline":
        from .timeline.cli import run_timeline_command

        return run_timeline_command(arguments)
    if arguments.command == "maintenance":
        from .maintenance_cli import run_maintenance_command

        return run_maintenance_command(arguments)
    if arguments.command == "sync":
        from .sync.cli import run_sync_command

        return run_sync_command(arguments)
    return 0


def _default_task_database() -> Path:
    configured = os.environ.get("CONTINUUM_TASK_DB")
    if configured:
        return Path(configured)
    data_dir = os.environ.get("CONTINUUM_DATA_DIR")
    if data_dir:
        return Path(data_dir) / "tasks.db"
    return Path.home() / ".continuum" / "tasks.db"


def _default_evidence_database() -> Path:
    configured = os.environ.get("CONTINUUM_EVIDENCE_DB")
    if configured:
        return Path(configured)
    data_dir = os.environ.get("CONTINUUM_DATA_DIR")
    if data_dir:
        return Path(data_dir) / "evidence.db"
    return Path.home() / ".continuum" / "evidence.db"


def _default_memory_database() -> Path:
    configured = os.environ.get("CONTINUUM_MEMORY_DB")
    if configured:
        return Path(configured)
    data_dir = os.environ.get("CONTINUUM_DATA_DIR")
    if data_dir:
        return Path(data_dir) / "memory.db"
    return Path.home() / ".continuum" / "memory.db"


def _run_memory_command(arguments: argparse.Namespace) -> int:
    try:
        if arguments.memory_command == "extract" and arguments.dry_run:
            result = _run_memory_extract(None, arguments)
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            return 0
        with MemoryStore(arguments.db) as store:
            if arguments.memory_command == "enqueue":
                candidate_id = store.enqueue_candidate(
                    content=arguments.content, subject=arguments.subject, predicate=arguments.predicate,
                    value=arguments.value, kind=arguments.kind, scope=arguments.scope,
                    sensitivity=arguments.sensitivity, confidence=arguments.confidence,
                    valid_from=arguments.valid_from, valid_to=arguments.valid_to,
                    evidence_ids=arguments.evidence_id, evidence_versions=arguments.evidence_version,
                    source_role=arguments.source_role,
                )
                result = {"candidate_id": candidate_id}
            elif arguments.memory_command == "list":
                status = MemoryStatus(arguments.status) if arguments.status else None
                result = [memory.to_dict() for memory in store.list_memories(status)]
            elif arguments.memory_command == "review":
                result = store.review_memory(
                    arguments.memory_id, action=arguments.action, actor=arguments.actor,
                    reason=arguments.reason, expected_revision=arguments.expected_revision,
                ).to_dict()
            elif arguments.memory_command == "correct":
                result = store.correct_memory(
                    arguments.memory_id, content=arguments.content, value=arguments.value,
                    actor=arguments.actor, reason=arguments.reason, expected_revision=arguments.expected_revision,
                    valid_from=arguments.valid_from, valid_to=arguments.valid_to,
                ).to_dict()
            elif arguments.memory_command == "extract":
                result = _run_memory_extract(store, arguments)
            else:
                backend = (
                    HindsightMemoryBackend(arguments.hindsight_url)
                    if arguments.hindsight_url
                    else DisabledMemoryBackend()
                )
                queue = ExtractionQueue(store, backend)
                result = {
                    "processed": [memory.to_dict() for memory in queue.process_all(arguments.limit)],
                    "synced": [] if not arguments.hindsight_url else [memory.to_dict() for memory in queue.sync_approved(arguments.limit)],
                    "deleted": 0 if not arguments.hindsight_url else queue.delete_retracted(arguments.limit),
                }
    except (OSError, ValueError, RuntimeError) as error:
        print(f"错误: {error}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


def _run_memory_extract(store: MemoryStore | None, arguments: argparse.Namespace) -> dict[str, object]:
    from .memory.evidence_reader import EvidenceReader
    from .memory.extraction import (
        LLMExtractorConfig,
        LLMMemoryExtractor,
        RuleMemoryExtractor,
        normalize_scope_key,
        resolve_default_codex_command,
    )

    scopes = tuple(arguments.scope) if arguments.scope else ("*",)
    with EvidenceReader(arguments.evidence_db) as reader:
        messages = reader.list_messages(role="user", source=arguments.source, allowed_scopes=scopes, limit=arguments.limit)

    rule_extractor = RuleMemoryExtractor()
    command = arguments.ai_command
    base_url = arguments.ai_base_url
    model = arguments.ai_model
    api_key = os.environ.get(arguments.ai_api_key_env) or None
    if arguments.mode in {"auto", "llm"} and not command and not (base_url and model):
        command = resolve_default_codex_command()

    use_llm = arguments.mode == "llm" or (arguments.mode == "auto" and bool(command or (base_url and model)))
    extractor: LLMMemoryExtractor | RuleMemoryExtractor
    if use_llm:
        extractor = LLMMemoryExtractor(
            LLMExtractorConfig(
                command=command,
                base_url=base_url,
                model=model,
                api_key=api_key,
                min_confidence=arguments.min_confidence,
                fallback_to_rule=(arguments.mode != "llm"),
            ),
            rule_fallback=rule_extractor,
        )
    else:
        extractor = rule_extractor

    batch_size = max(1, int(arguments.batch_size))
    extracted_all = []
    seen_batch_keys: set[tuple[str, str, str, str]] = set()
    modes: list[str] = []
    fallback_reasons: list[str] = []
    for index in range(0, len(messages), batch_size):
        batch = messages[index : index + batch_size]
        batch_result = extractor.extract_batch(batch)
        modes.append(batch_result.mode)
        if batch_result.fallback_reason:
            fallback_reasons.append(batch_result.fallback_reason)
        for cand in batch_result.candidates:
            key = (normalize_scope_key(cand.scope), cand.fact.subject.lower(), cand.fact.predicate.lower(), cand.fact.value.lower())
            if key in seen_batch_keys:
                continue
            seen_batch_keys.add(key)
            extracted_all.append(cand)

    enqueued_count = 0
    duplicates_skipped = 0
    skipped_retracted = 0
    pending_created = 0
    if store is not None and not arguments.dry_run:
        existing_memories = {m.memory_id for m in store.list_memories()}
        new_candidate_ids: list[str] = []
        for item in extracted_all:
            returned_id = store.enqueue_candidate(
                content=item.fact.content,
                subject=item.fact.subject,
                predicate=item.fact.predicate,
                value=item.fact.value,
                kind=item.fact.kind,
                scope=item.scope,
                sensitivity="normal",
                evidence_ids=(item.evidence_id,),
                evidence_versions=(item.evidence_version,),
                confidence=item.fact.confidence,
                source_role="user",
                valid_from=item.fact.valid_from,
                valid_to=item.fact.valid_to,
            )
            if returned_id is None:
                skipped_retracted += 1
            elif returned_id in existing_memories or returned_id in new_candidate_ids:
                duplicates_skipped += 1
            elif returned_id.startswith("cand-"):
                new_candidate_ids.append(returned_id)
                enqueued_count += 1
            else:
                duplicates_skipped += 1

        for candidate_id in new_candidate_ids:
            memory = store.create_memory_from_candidate(candidate_id)
            if memory.memory_id not in existing_memories and memory.status in {MemoryStatus.PENDING, MemoryStatus.DISPUTED}:
                pending_created += 1
                existing_memories.add(memory.memory_id)

    return {
        "messages_scanned": len(messages),
        "candidates_extracted": len(extracted_all),
        "candidates_enqueued": enqueued_count,
        "duplicates_skipped": duplicates_skipped,
        "skipped_retracted": skipped_retracted,
        "pending_memories_created": pending_created,
        "dry_run": bool(arguments.dry_run),
        "modes": sorted(set(modes)),
        "fallback_reasons": fallback_reasons,
        "candidates": [item.to_dict() for item in extracted_all],
    }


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
                ).to_view()
            elif arguments.task_command == "get":
                result = store.get_task(arguments.task_id).to_view()
            elif arguments.task_command == "list":
                result = [
                    task.to_view()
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
                ).to_view()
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
                ).to_view()
            else:
                result = store.reopen_task(
                    arguments.task_id,
                    expected_revision=arguments.expected_revision,
                    actor=arguments.actor,
                    reason=arguments.reason,
                    evidence_refs=arguments.evidence_ref,
                ).to_view()
    except TaskStoreError as error:
        print(f"错误: {error}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
