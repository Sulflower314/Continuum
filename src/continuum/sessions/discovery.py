"""发现并导入本机的 AI 会话文件。"""

from __future__ import annotations

import hashlib
import os
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any, Iterable, Iterator

from continuum.evidence.importer import import_records
from continuum.evidence.models import ImportReport
from continuum.evidence.store import EvidenceStore, _file_prefix_hasher

from .claude_code import normalize_claude_record, iter_claude_code_project
from .chatgpt_export import SOURCE as CHATGPT_SOURCE, is_conversations_file, read_chatgpt_records
from .codex import is_codex_history_sqlite, iter_codex_rollout, iter_codex_sqlite_history, normalize_codex_record
from .common import parse_json_line
from .local_history import LOCAL_HISTORY_DIRS, history_glob, read_history_records

CLAUDE_SOURCE = "claude-code"
SUPPORTED_SOURCES = ("codex", CLAUDE_SOURCE, *LOCAL_HISTORY_DIRS, CHATGPT_SOURCE)


def _home_directory() -> Path:
    value = os.environ.get("USERPROFILE") or os.environ.get("HOME")
    return Path(value).expanduser() if value else Path.home()


def default_session_roots(source: str) -> tuple[Path, ...]:
    """返回来源的默认会话根目录。"""
    if source == "codex":
        codex_home = Path(os.environ.get("CODEX_HOME") or _home_directory() / ".codex").expanduser()
        sqlite_files = sorted(codex_home.glob("thread_history_*.sqlite")) if codex_home.is_dir() else []
        return (codex_home / "sessions", codex_home / "archived_sessions", *sqlite_files)
    if source == CLAUDE_SOURCE:
        config_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or _home_directory() / ".claude").expanduser()
        return (config_dir / "projects",)
    if source == "deepseek-harness" and os.environ.get("DSH_HOME"):
        return (Path(os.environ["DSH_HOME"]).expanduser() / "sessions",)
    if source in LOCAL_HISTORY_DIRS:
        return (_home_directory() / LOCAL_HISTORY_DIRS[source],)
    raise ValueError(f"不支持的会话来源: {source}")


def discover_session_files(source: str, roots: Iterable[Path | str] | None = None) -> list[Path]:
    """递归发现来源目录下的 JSONL 会话文件并按路径排序。"""
    if source == CHATGPT_SOURCE:
        if roots is None:
            raise ValueError("ChatGPT 导出需要 --root 指定 ZIP 或已解压的目录")
        exports: set[Path] = set()
        for root in map(Path, roots):
            path = root.expanduser()
            if path.is_file() and (path.suffix.casefold() == ".zip" or is_conversations_file(path.name)):
                exports.add(path.resolve())
            elif path.is_dir():
                exports.update(file.resolve() for file in path.rglob("*.json") if is_conversations_file(file.name))
        return sorted(exports, key=lambda file: str(file).casefold())
    search_roots = tuple(Path(root).expanduser() for root in roots) if roots is not None else default_session_roots(source)
    files: dict[str, Path] = {}
    pattern = history_glob(source)
    for root in search_roots:
        if root.is_file():
            accepted = (
                root.suffix.lower() == ".jsonl"
                or (source == "deepseek-harness" and root.name.casefold().endswith(".jsonl.zstd"))
                or (source == "codex" and is_codex_history_sqlite(root))
            )
            candidates: Iterable[Path] = (root,) if accepted else ()
        elif root.is_dir():
            candidates = list(root.rglob(pattern))
            if source == "codex":
                candidates.extend(p for p in root.glob("thread_history_*.sqlite") if p.is_file())
        else:
            candidates = ()
        for path in candidates:
            if path.is_file():
                resolved = path.resolve()
                files[str(resolved).casefold()] = resolved
    ordered = [files[key] for key in sorted(files)]
    if source == "codex":
        # JSONL rollout 优先于 thread_history SQLite，确保 SQLite 只补齐缺失或未被 JSONL 覆盖的会话
        ordered.sort(key=lambda p: (1 if is_codex_history_sqlite(p) else 0, str(p).casefold()))
    return ordered


def iter_session_records(path: Path | str, source: str, *, account: str = "local") -> Iterator[dict[str, object]]:
    """按来源解析一个会话文件。"""
    if source == "codex":
        if is_codex_history_sqlite(path):
            yield from iter_codex_sqlite_history(path, account=account)
        else:
            yield from iter_codex_rollout(path, account=account)
        return
    if source == CLAUDE_SOURCE:
        yield from iter_claude_code_project(path, account=account)
        return
    if source in LOCAL_HISTORY_DIRS:
        yield from (record for _, record in read_history_records(Path(path), source, account) if record is not None)
        return
    if source == CHATGPT_SOURCE:
        yield from (record for _, record in read_chatgpt_records(Path(path), account) if record is not None)
        return
    raise ValueError(f"不支持的会话来源: {source}")


def _parser_context(source: str) -> dict[str, Any]:
    if source == "codex":
        return {
            "state": {"session_id": "", "workspace": ""},
            "used_ids": {},
        }
    return {"state": {"session_id": "", "workspace": ""}, "used_ids": {}}


def _normalize_record(
    record: dict[str, Any],
    path: Path,
    source: str,
    account: str,
    context: dict[str, Any],
) -> dict[str, Any] | None:
    if source == "codex":
        normalized = normalize_codex_record(record, path, **context)
    else:
        normalized = normalize_claude_record(record, path, **context)
    if normalized is not None:
        normalized["account"] = account
    return normalized


def _prime_context(path: Path, source: str, offset: int, context: dict[str, Any]) -> None:
    if offset == 0:
        return
    with path.open("rb") as handle:
        while handle.tell() < offset:
            raw_line = handle.readline()
            if not raw_line:
                break
            item, failed = parse_json_line(raw_line)
            if not failed and item is not None:
                _normalize_record(item, path, source, "", context)


def _read_session_suffix(
    path: Path,
    source: str,
    account: str,
    start_offset: int,
    start_line: int,
    file_size: int,
    context: dict[str, Any],
) -> tuple[list[tuple[int, dict[str, Any], dict[str, Any]]], int, int, str, int]:
    if start_offset:
        prefix_hasher = _file_prefix_hasher(path, start_offset)
    else:
        prefix_hasher = hashlib.sha256()
    records: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
    parse_failed_lines = 0
    line_number = start_line
    end_offset = start_offset
    with path.open("rb") as handle:
        handle.seek(start_offset)
        while True:
            raw_line = handle.readline()
            if not raw_line:
                break
            end_offset = handle.tell()
            line_number += 1
            prefix_hasher.update(raw_line)
            item, failed = parse_json_line(raw_line)
            if failed:
                parse_failed_lines += 1
                continue
            if item is None:
                continue
            normalized = _normalize_record(item, path, source, account, context)
            if normalized is not None:
                records.append((line_number, normalized, item))
    return records, end_offset, line_number, prefix_hasher.hexdigest(), parse_failed_lines


def _checkpoint_key(path: Path, source: str, account: str) -> str:
    return f"{path.resolve()}|source={source}|account={account}"


def _load_checkpoint(path: Path, source: str, account: str, file_size: int, index_db: Path | str, archive_dir: Path | str) -> tuple[int, int, bool, str]:
    key = _checkpoint_key(path, source, account)
    with EvidenceStore(index_db, archive_dir) as store:
        checkpoint = store.get_checkpoint(key)
    if checkpoint is None:
        return 0, 0, False, hashlib.sha256().hexdigest()
    offset = int(checkpoint["byte_offset"])
    prefix_hash = str(checkpoint["prefix_hash"] or "")
    valid = 0 <= offset <= file_size and bool(prefix_hash)
    if valid:
        valid = _file_prefix_hasher(path, offset).hexdigest() == prefix_hash
    if not valid:
        return 0, 0, False, hashlib.sha256().hexdigest()
    return offset, int(checkpoint["line_number"]), bool(checkpoint["completed"]), prefix_hash


def _save_checkpoint(
    path: Path,
    source: str,
    account: str,
    index_db: Path | str,
    archive_dir: Path | str,
    offset: int,
    line_number: int,
    file_size: int,
    prefix_hash: str,
) -> None:
    with EvidenceStore(index_db, archive_dir) as store:
        store.set_checkpoint(_checkpoint_key(path, source, account), offset, line_number, file_size, True, prefix_hash)


def _empty_file_report(dry_run: bool, *, unauthorized: bool = False, unreadable: bool = False) -> ImportReport:
    return ImportReport(
        files_seen=1,
        sessions_seen=0,
        messages_seen=0,
        messages_imported=0,
        duplicates=0,
        unknown_time_count=0,
        failed_count=0,
        dry_run=dry_run,
        start_time=None,
        end_time=None,
        unreadable_files=int(unreadable),
        unauthorized_files=int(unauthorized),
        parse_failed_lines=0,
    )


def _prepare_explicit_roots(roots: Iterable[Path | str], dry_run: bool) -> tuple[list[Path], list[ImportReport]]:
    valid_roots: list[Path] = []
    failures: list[ImportReport] = []
    for raw_root in roots:
        root = Path(raw_root).expanduser()
        try:
            if not root.exists():
                failures.append(_empty_file_report(dry_run, unreadable=True))
                continue
            if root.is_dir():
                next(root.iterdir(), None)
            valid_roots.append(root)
        except PermissionError:
            failures.append(_empty_file_report(dry_run, unauthorized=True))
        except OSError:
            failures.append(_empty_file_report(dry_run, unreadable=True))
    return valid_roots, failures


def _existing_codex_jsonl_sessions(index_db: Path | str) -> set[str]:
    """查询证据库中已由 .jsonl rollout 导入的 Codex session_id，避免 SQLite 历史库重复写入。"""
    db_path = Path(index_db).expanduser()
    if not db_path.is_file():
        return set()
    try:
        con = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            rows = con.execute(
                "SELECT DISTINCT session_id FROM messages WHERE source = 'codex' AND lower(source_path) LIKE '%.jsonl'"
            ).fetchall()
            return {str(r[0]) for r in rows if r[0]}
        finally:
            con.close()
    except sqlite3.Error:
        return set()


def _stat_signature(path: Path, source: str) -> tuple[int, int, str]:
    """为整文件解析来源构造快速跳过指纹（尺寸 + mtime_ns + 关联元数据文件）。"""
    effective = path
    parts: list[str] = []
    if source in {"antigravity", "antigravity-cli"} and path.name == "transcript.jsonl":
        full_candidate = path.with_name("transcript_full.jsonl")
        if full_candidate.is_file():
            effective = full_candidate
        if len(path.parents) >= 5 and path.parent.name == "logs" and path.parents[1].name == ".system_generated" and path.parents[3].name == "brain":
            summary_db = path.parents[4] / "conversation_summaries.db"
            if summary_db.is_file():
                s_stat = summary_db.stat()
                parts.append(f"summary:{s_stat.st_size}:{s_stat.st_mtime_ns}")
    stat = effective.stat()
    parts.insert(0, f"stat:{effective.name}:{stat.st_size}:{stat.st_mtime_ns}")
    return stat.st_size, stat.st_mtime_ns, "|".join(parts)


def _cached_stat_duplicate_count(
    path: Path, source: str, account: str, index_db: Path | str, archive_dir: Path | str, signature: str
) -> int | None:
    """若文件 stat 指纹未变，返回上次已见消息数（供快速跳过并保留准确的 duplicates 计数）；否则返回 None。"""
    key = _checkpoint_key(path, source, account)
    with EvidenceStore(index_db, archive_dir) as store:
        checkpoint = store.get_checkpoint(key)
    if checkpoint is None or not bool(checkpoint["completed"]):
        return None
    stored = str(checkpoint["prefix_hash"] or "")
    prefix = f"{signature}|msgs="
    if stored.startswith(prefix):
        try:
            return max(0, int(stored[len(prefix) :]))
        except ValueError:
            return 0
    return None


def _import_session_file(
    path: Path,
    source: str,
    archive_dir: Path | str,
    index_db: Path | str,
    *,
    account: str,
    dry_run: bool,
) -> ImportReport:
    try:
        if source == "codex" and is_codex_history_sqlite(path):
            file_size, mtime_ns, signature = _stat_signature(path, source)
            if not dry_run:
                cached_msgs = _cached_stat_duplicate_count(path, source, account, index_db, archive_dir, signature)
                if cached_msgs is not None:
                    return replace(_empty_file_report(False), duplicates=cached_msgs)
            skip_ids = _existing_codex_jsonl_sessions(index_db)
            sqlite_records = list(iter_codex_sqlite_history(path, account=account, skip_session_ids=skip_ids))
            report = import_records(
                sqlite_records,
                archive_dir,
                index_db,
                source_path=path,
                source=source,
                dry_run=dry_run,
            )
            if not dry_run:
                _save_checkpoint(
                    path, source, account, index_db, archive_dir,
                    file_size, mtime_ns, file_size, f"{signature}|msgs={report.messages_seen}",
                )
            return replace(report, files_seen=1)
        if source in LOCAL_HISTORY_DIRS or source == CHATGPT_SOURCE:
            file_size, mtime_ns, signature = _stat_signature(path, source)
            if not dry_run:
                cached_msgs = _cached_stat_duplicate_count(path, source, account, index_db, archive_dir, signature)
                if cached_msgs is not None:
                    return replace(_empty_file_report(False), duplicates=cached_msgs)
            reader = read_chatgpt_records(path, account) if source == CHATGPT_SOURCE else read_history_records(path, source, account)
            parsed = list(reader)
            records = [(line, record) for line, record in parsed if record is not None]
            parse_failed = len(parsed) - len(records)
            report = import_records(
                (record for _, record in records),
                archive_dir, index_db, source_path=path, source=source, dry_run=dry_run,
                line_numbers=(line for line, _ in records),
            )
            if not dry_run:
                _save_checkpoint(
                    path, source, account, index_db, archive_dir,
                    file_size, mtime_ns, file_size, f"{signature}|msgs={report.messages_seen}",
                )
            return replace(
                report, files_seen=1, failed_count=report.failed_count + parse_failed,
                parse_failed_lines=parse_failed,
            )
        file_size = path.stat().st_size
        if not dry_run:
            start_offset, start_line, completed, _ = _load_checkpoint(path, source, account, file_size, index_db, archive_dir)
            if completed and start_offset == file_size:
                return _empty_file_report(False)
        else:
            start_offset, start_line = 0, 0
        context = _parser_context(source)
        _prime_context(path, source, start_offset, context)
        records, end_offset, line_number, prefix_hash, parse_failed = _read_session_suffix(
            path, source, account, start_offset, start_line, file_size, context,
        )
    except PermissionError:
        return _empty_file_report(dry_run, unauthorized=True)
    except OSError:
        return _empty_file_report(dry_run, unreadable=True)

    report = import_records(
        [item for _, item, _ in records],
        archive_dir,
        index_db,
        source_path=path,
        source=source,
        dry_run=dry_run,
        line_numbers=[line_number for line_number, _, _ in records],
        raw_records=[raw for _, _, raw in records],
    )
    if not dry_run:
        _save_checkpoint(path, source, account, index_db, archive_dir, end_offset, line_number, file_size, prefix_hash)
    return ImportReport(
        files_seen=1,
        sessions_seen=report.sessions_seen,
        messages_seen=report.messages_seen,
        messages_imported=report.messages_imported,
        duplicates=report.duplicates,
        unknown_time_count=report.unknown_time_count,
        failed_count=report.failed_count + parse_failed,
        dry_run=dry_run,
        start_time=report.start_time,
        end_time=report.end_time,
        unreadable_files=0,
        unauthorized_files=0,
        parse_failed_lines=parse_failed,
    )


def _merge_reports(reports: Iterable[ImportReport], *, dry_run: bool) -> ImportReport:
    items = list(reports)
    times = [value for report in items for value in (report.start_time, report.end_time) if value is not None]
    return ImportReport(
        files_seen=sum(report.files_seen for report in items),
        sessions_seen=sum(report.sessions_seen for report in items),
        messages_seen=sum(report.messages_seen for report in items),
        messages_imported=sum(report.messages_imported for report in items),
        duplicates=sum(report.duplicates for report in items),
        unknown_time_count=sum(report.unknown_time_count for report in items),
        failed_count=sum(report.failed_count for report in items),
        dry_run=dry_run,
        start_time=min(times) if times else None,
        end_time=max(times) if times else None,
        unreadable_files=sum(report.unreadable_files for report in items),
        unauthorized_files=sum(report.unauthorized_files for report in items),
        parse_failed_lines=sum(report.parse_failed_lines for report in items),
    )


def import_session_files(
    source: str,
    archive_dir: Path | str,
    index_db: Path | str,
    *,
    roots: Iterable[Path | str] | None = None,
    account: str = "local",
    dry_run: bool = False,
) -> ImportReport:
    """发现并增量导入一个来源的全部本地会话文件。"""
    root_failures: list[ImportReport] = []
    search_roots = roots
    if roots is not None:
        search_roots, root_failures = _prepare_explicit_roots(roots, dry_run)
    try:
        paths = discover_session_files(source, search_roots)
    except PermissionError:
        paths = []
        root_failures.append(_empty_file_report(dry_run, unauthorized=True))
    except OSError:
        paths = []
        root_failures.append(_empty_file_report(dry_run, unreadable=True))
    if source == CHATGPT_SOURCE and not paths and not root_failures:
        root_failures.append(_empty_file_report(dry_run, unreadable=True))
    reports = [
        _import_session_file(
            path,
            source,
            archive_dir,
            index_db,
            account=account,
            dry_run=dry_run,
        )
        for path in paths
    ]
    return _merge_reports(root_failures + reports, dry_run=dry_run)


def normalize_source(source: str) -> str:
    """统一 CLI 接受的来源别名。"""
    value = source.strip().lower().replace("_", "-")
    if value == "claude":
        return CLAUDE_SOURCE
    if value in SUPPORTED_SOURCES:
        return value
    raise ValueError(f"不支持的会话来源: {source}")
