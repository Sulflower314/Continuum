"""Continuum 数据生命周期、备份恢复和维护验证流程。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable
from unittest.mock import patch

from .evidence import EvidenceStore, import_jsonl
from .memory import DisabledMemoryBackend, MemoryStore
from .memory.queue import ExtractionQueue
from .sessions.coverage import default_coverage_report
from .tasks import TaskStore
from .timeline.report import TimelineReportStore, generate_timeline_report, resolve_report_window


MAINTENANCE_FORMAT_VERSION = 1
BACKUP_PREFIX = "backup-"
KNOWN_DATA_FILES = ("tasks.db", "evidence.db", "memory.db", "timeline.db")
KNOWN_DATA_DIRS = ("archive",)


class MaintenanceError(Exception):
    """维护操作失败。"""


@dataclass(frozen=True)
class BackupResult:
    backup_dir: Path
    manifest_path: Path
    files: int
    bytes: int
    removed_backups: tuple[str, ...]
    retention_days: int | None
    cleanup_after: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "backup_dir": str(self.backup_dir),
            "manifest_path": str(self.manifest_path),
            "files": self.files,
            "bytes": self.bytes,
            "removed_backups": list(self.removed_backups),
            "retention_days": self.retention_days,
            "cleanup_after": self.cleanup_after,
        }


def create_backup(
    data_dir: Path | str,
    backup_root: Path | str,
    *,
    generated_dir: Path | str | None = None,
    keep: int = 5,
    created_at: str | None = None,
    retention_days: int | None = None,
) -> BackupResult:
    """创建包含数据层和生成视图的可校验备份，并按数量轮换旧备份。"""

    if keep < 1:
        raise MaintenanceError("keep 必须是正整数")
    if retention_days is not None and retention_days < 0:
        raise MaintenanceError("retention_days 不能是负数")
    source_root = _safe_root(data_dir, "data_dir")
    destination_root = Path(backup_root).expanduser().resolve(strict=False)
    if destination_root == source_root or destination_root.is_relative_to(source_root):
        raise MaintenanceError("backup_root 不能位于 data_dir 内")
    generated = _optional_directory(generated_dir, "generated_dir")
    created_at_text = _timestamp(created_at, with_seconds=True)
    created_at_value = datetime.fromisoformat(created_at_text)
    cleanup_after = None
    if retention_days is not None:
        cleanup_after = (created_at_value + timedelta(days=retention_days)).isoformat(timespec="seconds")
    timestamp = created_at_value.strftime("%Y%m%dT%H%M%SZ")
    backup_dir = destination_root / f"{BACKUP_PREFIX}{timestamp}-{uuid.uuid4().hex[:8]}"
    if backup_dir.exists():
        raise MaintenanceError(f"备份目录已存在: {backup_dir}")
    backup_dir.mkdir(parents=True, exist_ok=False)
    entries: list[dict[str, Any]] = []
    try:
        for name in KNOWN_DATA_FILES:
            source = source_root / name
            if source.is_file():
                target = backup_dir / "data" / name
                _copy_database(source, target)
                entries.append(_manifest_entry(target, source_name=f"data/{name}"))
        for name in KNOWN_DATA_DIRS:
            source = source_root / name
            if source.is_dir():
                for file_path in _copy_tree(source, backup_dir / "data" / name):
                    entries.append(_manifest_entry(file_path, source_name=str(file_path.relative_to(backup_dir))))
        if generated is not None and generated.exists():
            for file_path in _copy_tree(generated, backup_dir / "generated"):
                entries.append(_manifest_entry(file_path, source_name=str(file_path.relative_to(backup_dir))))
        manifest = {
            "format_version": MAINTENANCE_FORMAT_VERSION,
            "created_at": created_at_text,
            "retention_days": retention_days,
            "cleanup_after": cleanup_after,
            "data_dir_name": source_root.name,
            "generated_dir": str(generated) if generated is not None else None,
            "files": sorted(entries, key=lambda item: item["path"]),
        }
        manifest_path = backup_dir / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        candidates = sorted(
            item for item in destination_root.glob(f"{BACKUP_PREFIX}*") if item.is_dir()
        )
        removed: list[str] = []
        for old in candidates[:-keep]:
            shutil.rmtree(old)
            removed.append(old.name)
        return BackupResult(
            backup_dir=backup_dir,
            manifest_path=manifest_path,
            files=len(entries),
            bytes=sum(int(item["size"]) for item in entries),
            removed_backups=tuple(removed),
            retention_days=retention_days,
            cleanup_after=cleanup_after,
        )
    except Exception:
        shutil.rmtree(backup_dir, ignore_errors=True)
        raise


def restore_backup(
    backup_dir: Path | str,
    data_dir: Path | str,
    *,
    generated_dir: Path | str | None = None,
    replace: bool = False,
) -> dict[str, Any]:
    """校验备份清单后恢复到新的数据目录和生成目录。"""

    backup = Path(backup_dir).expanduser().resolve(strict=False)
    manifest = _read_manifest(backup)
    target_data = _safe_root(data_dir, "data_dir", allow_missing=True)
    target_generated = _optional_directory(generated_dir, "generated_dir", allow_missing=True)
    if target_data == backup or target_data.is_relative_to(backup):
        raise MaintenanceError("恢复目标不能位于备份目录内")
    if target_generated is not None and (target_generated == backup or target_generated.is_relative_to(backup)):
        raise MaintenanceError("生成目录恢复目标不能位于备份目录内")
    if target_generated is not None and _paths_overlap(target_data, target_generated):
        raise MaintenanceError("生成目录恢复目标不能与数据目录重叠")
    if not replace:
        if target_data.exists() and any(target_data.iterdir()):
            raise MaintenanceError(f"恢复目标已有内容，需要 --replace: {target_data}")
        if target_generated is not None and target_generated.exists() and any(target_generated.iterdir()):
            raise MaintenanceError(f"生成目录已有内容，需要 --replace: {target_generated}")
    target_data.parent.mkdir(parents=True, exist_ok=True)
    staging_root = Path(tempfile.mkdtemp(prefix="continuum-restore-", dir=str(target_data.parent)))
    staged_data = staging_root / "data"
    staged_generated = staging_root / "generated"
    try:
        for item in manifest["files"]:
            relative = _manifest_path(item)
            source = backup / relative
            if not source.is_file():
                raise MaintenanceError(f"备份文件缺失: {source}")
            _verify_file(source, item)
            if relative.parts[0] == "data":
                target = staged_data / Path(*relative.parts[1:])
            elif relative.parts[0] == "generated":
                target = staged_generated / Path(*relative.parts[1:])
            else:
                raise MaintenanceError(f"备份路径不受支持: {relative}")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        _replace_directory(staged_data, target_data, replace=replace)
        if target_generated is not None:
            _replace_directory(staged_generated, target_generated, replace=replace)
        migration = migrate_data(target_data)
        return {
            "backup_dir": str(backup),
            "data_dir": str(target_data),
            "generated_dir": str(target_generated) if target_generated is not None else None,
            "files": len(manifest["files"]),
            "verified": True,
            "migration": migration,
            "cleanup_after": manifest.get("cleanup_after"),
        }
    finally:
        shutil.rmtree(staging_root, ignore_errors=True)


def migrate_data(data_dir: Path | str) -> dict[str, Any]:
    """打开已有数据层，触发各自的向前兼容 schema 迁移。"""

    root = _safe_root(data_dir, "data_dir")
    results: dict[str, str] = {}
    indexes: dict[str, str] = {}
    task_db = root / "tasks.db"
    if task_db.exists():
        with TaskStore(task_db):
            pass
        results["tasks.db"] = "migrated"
    evidence_db = root / "evidence.db"
    if evidence_db.exists():
        with EvidenceStore(evidence_db, root / "archive") as store:
            _rebuild_evidence_fts(store)
        results["evidence.db"] = "migrated"
        indexes["evidence_fts"] = "rebuilt"
    memory_db = root / "memory.db"
    if memory_db.exists():
        with MemoryStore(memory_db):
            pass
        results["memory.db"] = "migrated"
    timeline_db = root / "timeline.db"
    if timeline_db.exists():
        store = TimelineReportStore(timeline_db)
        store.open()
        store.close()
        results["timeline.db"] = "migrated"
    return {"data_dir": str(root), "databases": results, "indexes": indexes}


def delete_data(
    data_dir: Path | str,
    *,
    generated_dir: Path | str | None = None,
    confirmation: str,
) -> dict[str, Any]:
    """删除用户指定数据根下的 Continuum 数据层和生成视图。"""

    if confirmation != "DELETE":
        raise MaintenanceError("删除操作必须提供 --confirm DELETE")
    root = _safe_root(data_dir, "data_dir")
    generated = _optional_directory(generated_dir, "generated_dir")
    targets = [root / name for name in KNOWN_DATA_FILES]
    targets.extend(root / name for name in KNOWN_DATA_DIRS)
    if generated is not None:
        targets.append(generated)
    removed: list[str] = []
    for target in targets:
        if not target.exists():
            continue
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
        removed.append(str(target))
    return {"data_dir": str(root), "removed": removed, "verified_empty": _verify_deleted(targets)}


def measure_data(
    data_dir: Path | str,
    *,
    generated_dir: Path | str | None = None,
) -> dict[str, Any]:
    """记录存储、覆盖、接续延迟和 token/cost 的测量结果与方法。"""

    root = _safe_root(data_dir, "data_dir")
    generated = _optional_directory(generated_dir, "generated_dir")
    measured_paths = [root]
    if generated is not None and generated != root:
        measured_paths.append(generated)
    storage_bytes = sum(_directory_bytes(path) for path in measured_paths)
    file_count = sum(_directory_files(path) for path in measured_paths)
    counts = _database_counts(root)
    report_bytes = _text_bytes(generated / "报告" if generated is not None else None)
    estimated_tokens = (report_bytes + 3) // 4
    coverage = default_coverage_report().to_dict()
    return {
        "data_dir": str(root),
        "generated_dir": str(generated) if generated is not None else None,
        "storage": {"bytes": storage_bytes, "files": file_count},
        "counts": counts,
        "coverage": coverage["counts"],
        "continuity_latency_seconds": None,
        "estimated_report_tokens": estimated_tokens,
        "actual_inference_cost": None,
        "measurement_method": {
            "storage": "递归统计 data_dir 和 generated_dir 下的文件字节数",
            "coverage": "读取默认覆盖矩阵的 covered、partial、unavailable 计数",
            "continuity_latency": "当前没有采集任务接续起止时间，因此保留 null，接入运行日志后计算 end-start",
            "tokens": "对生成报告 UTF-8 字节数按 ceil(bytes/4) 估算",
            "inference_cost": "当前未接入模型供应商账单或 tokenizer，保留 null",
        },
    }


def verify_maintenance_flow() -> dict[str, Any]:
    """在临时合成数据上演练增量、损坏、重试、备份、恢复、迁移和删除。"""

    checks: dict[str, dict[str, Any]] = {}
    with tempfile.TemporaryDirectory(prefix="continuum-maintenance-") as temporary:
        root = Path(temporary)
        data = root / "data"
        archive = data / "archive"
        data.mkdir()
        input_path = root / "source.jsonl"
        input_path.write_text(
            json.dumps({"session_id": "s", "message_id": "m1", "content": "第一条", "event_time": "2026-01-01"}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        evidence = data / "evidence.db"
        first = import_jsonl(input_path, archive, evidence, source="synthetic")
        input_path.write_text(
            input_path.read_text(encoding="utf-8")
            + json.dumps({"session_id": "s", "message_id": "m2", "content": "第二条", "event_time": "2026-01-02"}, ensure_ascii=False)
            + "\n坏 JSON\n",
            encoding="utf-8",
        )
        second = import_jsonl(input_path, archive, evidence, source="synthetic")
        third = import_jsonl(input_path, archive, evidence, source="synthetic")
        checks["incremental_import"] = {
            "passed": first.messages_imported == 1 and second.messages_imported == 1 and second.failed_count == 1 and third.messages_imported == 0,
            "first_imported": first.messages_imported,
            "second_imported": second.messages_imported,
            "second_failed": second.failed_count,
            "third_imported": third.messages_imported,
        }

        retry_input = root / "retry.jsonl"
        retry_input.write_text(json.dumps({"session_id": "r", "message_id": "m1", "content": "可重试", "event_time": "2026-01-03"}) + "\n", encoding="utf-8")
        retry_db = data / "retry.db"
        retry_archive = data / "retry-archive"
        with patch.object(EvidenceStore, "archive_record", side_effect=OSError("synthetic interruption")):
            try:
                import_jsonl(retry_input, retry_archive, retry_db, source="synthetic")
            except OSError:
                pass
        recovered = import_jsonl(retry_input, retry_archive, retry_db, source="synthetic")
        checks["failure_retry"] = {"passed": recovered.messages_imported == 1, "recovered": recovered.messages_imported}

        task_database = data / "tasks.db"
        with TaskStore(task_database) as store:
            store.create_task("task-1", "demo", "维护演练", actor="synthetic")
        generated = root / "generated"
        generated.mkdir()
        (generated / "状态.md").write_text("synthetic", encoding="utf-8")
        memory_database = data / "memory.db"
        with MemoryStore(memory_database) as store:
            store.enqueue_candidate(
                content="维护演练记忆",
                subject="Continuum",
                predicate="状态",
                value="维护演练",
                kind="fact",
                scope="demo",
                sensitivity="internal",
                confidence=0.9,
                valid_from="2026-01-10",
                valid_to=None,
                evidence_ids=["synthetic-evidence"],
                evidence_versions=[1],
                source_role="synthetic",
            )
            local_queue = ExtractionQueue(store, DisabledMemoryBackend())
            local_memory = local_queue.process_one()
        timeline_database = data / "timeline.db"
        report = generate_timeline_report(
            evidence,
            task_database,
            timeline_database,
            generated,
            window=resolve_report_window("monthly", year=2026, month=1),
            timeline="event",
            generated_at="2026-02-01T00:00:00+00:00",
        )
        checks["model_service_unavailable"] = {
            "passed": local_memory is not None and (memory_database).is_file(),
            "status": "offline_backends_remain_local",
            "method": "使用 DisabledMemoryBackend 完成本地记忆登记，不调用外部 Hindsight",
        }
        backup_root = root / "backups"
        backup_one = create_backup(
            data,
            backup_root,
            generated_dir=generated,
            keep=2,
            created_at="2026-01-10T00:00:00+00:00",
            retention_days=30,
        )
        manifest_one = json.loads(backup_one.manifest_path.read_text(encoding="utf-8"))
        backup_two = create_backup(
            data,
            backup_root,
            generated_dir=generated,
            keep=1,
            created_at="2026-01-11T00:00:00+00:00",
            retention_days=30,
        )
        checks["backup_rotation"] = {"passed": backup_one.backup_dir.name in backup_two.removed_backups, "removed": list(backup_two.removed_backups)}
        checks["backup_retention"] = {
            "passed": manifest_one["cleanup_after"] == "2026-02-09T00:00:00+00:00",
            "cleanup_after": manifest_one["cleanup_after"],
        }
        restored_data = root / "restored-data"
        restored_generated = root / "restored-generated"
        restored = restore_backup(backup_two.backup_dir, restored_data, generated_dir=restored_generated)
        checks["restore"] = {
            "passed": restored["verified"]
            and all((restored_data / name).is_file() for name in ("tasks.db", "evidence.db", "memory.db", "timeline.db"))
            and (restored_generated / "报告" / "时间线" / report.output_path.name).is_file(),
            "migration": restored["migration"],
        }

        migrated = migrate_data(restored_data)
        checks["migration"] = {
            "passed": all(value == "migrated" for value in migrated["databases"].values())
            and migrated["indexes"].get("evidence_fts") == "rebuilt",
            "databases": migrated["databases"],
            "indexes": migrated["indexes"],
        }
        restored_files = {
            "tasks": (restored_data / "tasks.db").is_file(),
            "evidence": (restored_data / "evidence.db").is_file(),
            "memory": (restored_data / "memory.db").is_file(),
            "timeline": (restored_data / "timeline.db").is_file(),
            "report_view": (restored_generated / "报告" / "时间线" / report.output_path.name).is_file(),
        }
        checks["restored_indexes_and_views"] = {"passed": all(restored_files.values()), "files": restored_files}
        deleted = delete_data(restored_data, generated_dir=restored_generated, confirmation="DELETE")
        delete_targets = [
            restored_data / name for name in KNOWN_DATA_FILES + KNOWN_DATA_DIRS
        ] + [restored_generated]
        checks["delete"] = {
            "passed": deleted["verified_empty"] and _verify_deleted(delete_targets),
            "removed": deleted["removed"],
        }
        reimport_path = root / "reimport.jsonl"
        reimport_path.write_text(input_path.read_text(encoding="utf-8").splitlines()[0] + "\n", encoding="utf-8")
        reimported = import_jsonl(reimport_path, restored_data / "archive", restored_data / "evidence.db", source="synthetic")
        checks["reimport_after_delete"] = {
            "passed": reimported.messages_imported == 1 and (restored_data / "evidence.db").is_file(),
            "messages_imported": reimported.messages_imported,
            "failed": reimported.failed_count,
        }
        checks["measurement"] = {"passed": measure_data(data, generated_dir=generated)["storage"]["files"] > 0}
    passed = all(item["passed"] for item in checks.values())
    return {"passed": passed, "checks": checks}


def _safe_root(value: Path | str, label: str, *, allow_missing: bool = False) -> Path:
    path = Path(value).expanduser().resolve(strict=False)
    if not allow_missing and not path.exists():
        raise MaintenanceError(f"{label}不存在: {path}")
    if path.exists() and not path.is_dir():
        raise MaintenanceError(f"{label}必须是目录: {path}")
    if path == Path(path.anchor) or path == Path.home().resolve():
        raise MaintenanceError(f"{label}不能是文件系统根目录或用户主目录")
    return path


def _optional_directory(value: Path | str | None, label: str, *, allow_missing: bool = False) -> Path | None:
    if value is None:
        return None
    path = Path(value).expanduser().resolve(strict=False)
    if path.exists() and not path.is_dir():
        raise MaintenanceError(f"{label}必须是目录: {path}")
    if not allow_missing and not path.exists():
        raise MaintenanceError(f"{label}不存在: {path}")
    if path == Path(path.anchor) or path == Path.home().resolve():
        raise MaintenanceError(f"{label}不能是文件系统根目录或用户主目录")
    return path


def _paths_overlap(left: Path, right: Path) -> bool:
    return left == right or left.is_relative_to(right) or right.is_relative_to(left)


def _rebuild_evidence_fts(store: EvidenceStore) -> None:
    if store.connection is None:
        raise MaintenanceError("证据库尚未打开")
    database = store.connection
    rows = database.execute(
        """
        SELECT messages.evidence_id, message_versions.content
        FROM messages
        JOIN message_versions
          ON message_versions.evidence_id = messages.evidence_id
         AND message_versions.version = messages.current_version
        ORDER BY messages.evidence_id
        """
    ).fetchall()
    database.execute("DELETE FROM messages_fts")
    for row in rows:
        cursor = database.execute(
            "INSERT INTO messages_fts (evidence_id, content) VALUES (?, ?)",
            (row["evidence_id"], row["content"]),
        )
        database.execute(
            "UPDATE messages SET fts_rowid = ? WHERE evidence_id = ?",
            (cursor.lastrowid, row["evidence_id"]),
        )
    database.commit()


def _copy_database(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    source_connection: sqlite3.Connection | None = None
    target_connection: sqlite3.Connection | None = None
    try:
        source_connection = sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        target_connection = sqlite3.connect(target)
        with source_connection:
            source_connection.backup(target_connection)
    except sqlite3.Error as error:
        raise MaintenanceError(f"无法备份 SQLite 数据库 {source}: {error}") from error
    finally:
        if target_connection is not None:
            target_connection.close()
        if source_connection is not None:
            source_connection.close()


def _copy_tree(source: Path, target: Path) -> list[Path]:
    copied: list[Path] = []
    for current, directories, filenames in os.walk(source, followlinks=False):
        directories.sort()
        filenames.sort()
        current_path = Path(current)
        for directory in directories:
            if (current_path / directory).is_symlink():
                raise MaintenanceError(f"备份不接受符号链接目录: {current_path / directory}")
        relative = current_path.relative_to(source)
        target_dir = target / relative
        target_dir.mkdir(parents=True, exist_ok=True)
        for filename in filenames:
            source_file = current_path / filename
            if source_file.is_symlink():
                raise MaintenanceError(f"备份不接受符号链接: {source_file}")
            target_file = target_dir / filename
            shutil.copy2(source_file, target_file)
            copied.append(target_file)
    return copied


def _manifest_entry(path: Path, *, source_name: str) -> dict[str, Any]:
    return {"path": source_name, "size": path.stat().st_size, "sha256": _sha256(path)}


def _read_manifest(backup: Path) -> dict[str, Any]:
    path = backup / "manifest.json"
    if not path.is_file():
        raise MaintenanceError(f"备份缺少 manifest.json: {backup}")
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise MaintenanceError(f"无法读取备份清单: {path}") from error
    if not isinstance(manifest, dict):
        raise MaintenanceError("备份清单必须是 JSON 对象")
    if manifest.get("format_version") != MAINTENANCE_FORMAT_VERSION or not isinstance(manifest.get("files"), list):
        raise MaintenanceError("备份清单版本不受支持")
    seen: set[str] = set()
    for item in manifest["files"]:
        if not isinstance(item, dict):
            raise MaintenanceError("备份清单包含无效文件条目")
        relative = _manifest_path(item)
        path_text = relative.as_posix()
        if path_text in seen:
            raise MaintenanceError(f"备份清单包含重复文件: {path_text}")
        seen.add(path_text)
    return manifest


def _manifest_path(item: dict[str, Any]) -> Path:
    value = item.get("path")
    if not isinstance(value, str) or not value:
        raise MaintenanceError("备份清单缺少文件路径")
    relative = Path(value)
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        raise MaintenanceError(f"备份路径不安全: {value}")
    if relative.parts[0] not in {"data", "generated"} or len(relative.parts) == 1:
        raise MaintenanceError(f"备份路径不受支持: {value}")
    return relative


def _verify_file(path: Path, expected: dict[str, Any]) -> None:
    try:
        size = int(expected["size"])
        sha256 = str(expected["sha256"])
    except (KeyError, TypeError, ValueError) as error:
        raise MaintenanceError(f"备份清单缺少校验字段: {path}") from error
    if path.stat().st_size != size or _sha256(path) != sha256:
        raise MaintenanceError(f"备份文件校验失败: {path}")


def _replace_directory(staged: Path, target: Path, *, replace: bool) -> None:
    if not staged.exists():
        if replace and target.exists():
            _remove_path(target)
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        if not replace:
            if not target.is_dir() or any(target.iterdir()):
                raise MaintenanceError(f"恢复目标已有内容: {target}")
            target.rmdir()
        else:
            old = target.parent / f".{target.name}.restore-old-{uuid.uuid4().hex[:8]}"
            target.rename(old)
            try:
                staged.rename(target)
            except Exception:
                old.rename(target)
                raise
            _remove_path(old)
            return
    staged.rename(target)


def _remove_path(path: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()


def _verify_deleted(targets: Iterable[Path]) -> bool:
    return all(not target.exists() for target in targets)


def _timestamp(value: str | None, *, with_seconds: bool = False) -> str:
    if value is None:
        now = datetime.now(timezone.utc)
        return now.strftime("%Y%m%dT%H%M%SZ") if not with_seconds else now.isoformat(timespec="seconds")
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as error:
        raise MaintenanceError("时间必须是 ISO 8601") from error
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    parsed = parsed.astimezone(timezone.utc)
    return parsed.isoformat(timespec="seconds") if with_seconds else parsed.strftime("%Y%m%dT%H%M%SZ")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _directory_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    if path.is_file():
        return path.stat().st_size
    return sum(file_path.stat().st_size for file_path in path.rglob("*") if file_path.is_file() and not file_path.is_symlink())


def _directory_files(path: Path) -> int:
    if not path.exists():
        return 0
    if path.is_file():
        return 1
    return sum(1 for file_path in path.rglob("*") if file_path.is_file() and not file_path.is_symlink())


def _text_bytes(path: Path | None) -> int:
    return _directory_bytes(path) if path is not None else 0


def _database_counts(root: Path) -> dict[str, int]:
    counts: dict[str, int] = {}
    for filename, table in (("tasks.db", "tasks"), ("evidence.db", "messages"), ("memory.db", "memories"), ("timeline.db", "timeline_reports")):
        path = root / filename
        if not path.is_file():
            continue
        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
            row = connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
            counts[filename] = int(row[0])
        except sqlite3.Error:
            counts[filename] = -1
        finally:
            if connection is not None:
                connection.close()
    return counts
