"""Continuum 同步配置读写（位于用户数据目录，绝不保存 API 密钥）。"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

from ..obsidian.home import default_generated_dir
from ..sessions.discovery import CLAUDE_SOURCE, normalize_source
from ..sessions.local_history import LOCAL_HISTORY_DIRS


DEFAULT_LOCAL_SOURCES: tuple[str, ...] = (
    "codex",
    CLAUDE_SOURCE,
    *LOCAL_HISTORY_DIRS.keys(),
)
DEFAULT_SCHEDULE_INTERVAL_MINUTES = 15
CONFIG_FILENAME = "sync-config.json"


def default_data_dir() -> Path:
    configured = os.environ.get("CONTINUUM_DATA_DIR")
    return Path(configured).expanduser() if configured else Path.home() / ".continuum"


def config_file_path(data_dir: Path | str | None = None) -> Path:
    root = Path(data_dir).expanduser() if data_dir is not None else default_data_dir()
    return root / CONFIG_FILENAME


@dataclass(frozen=True)
class SyncConfig:
    """持久化在用户数据目录中的同步配置（不存密钥）。"""

    data_dir: Path
    generated_dir: Path
    sync_enabled: bool = True
    sources: tuple[str, ...] = DEFAULT_LOCAL_SOURCES
    account: str = "local"
    scope: str = "all"
    project_ids: tuple[str, ...] = ()
    handwritten_dir: Path | None = None
    repository_root: Path | None = None
    chatgpt_inbox_dir: Path | None = None
    timeline_axis: str = "event"
    display_timezone: str | None = None
    schedule_interval_minutes: int = DEFAULT_SCHEDULE_INTERVAL_MINUTES
    schedule_on_logon: bool = True
    ai_daily_first: bool = True
    ai_base_url: str | None = None
    ai_model: str | None = None
    ai_command: str | None = None
    auto_backup_daily: bool = False
    backup_keep: int = 7
    backup_retention_days: int = 30

    @property
    def evidence_db(self) -> Path:
        return self.data_dir / "evidence.db"

    @property
    def archive_dir(self) -> Path:
        return self.data_dir / "archive"

    @property
    def task_db(self) -> Path:
        configured = os.environ.get("CONTINUUM_TASK_DB")
        return Path(configured).expanduser() if configured else self.data_dir / "tasks.db"

    @property
    def memory_db(self) -> Path:
        configured = os.environ.get("CONTINUUM_MEMORY_DB")
        return Path(configured).expanduser() if configured else self.data_dir / "memory.db"

    @property
    def timeline_db(self) -> Path:
        configured = os.environ.get("CONTINUUM_TIMELINE_DB")
        return Path(configured).expanduser() if configured else self.data_dir / "timeline.db"

    @property
    def backup_root(self) -> Path:
        configured = os.environ.get("CONTINUUM_BACKUP_DIR")
        return Path(configured).expanduser() if configured else self.data_dir.parent / f"{self.data_dir.name}-backups"

    @property
    def log_path(self) -> Path:
        return self.data_dir / "logs" / "sync.log"

    def resolved_ai_command(self) -> str | None:
        val = (self.ai_command or os.environ.get("CONTINUUM_AI_COMMAND") or "").strip()
        return val or None

    def resolved_ai_base_url(self) -> str | None:
        val = (self.ai_base_url or os.environ.get("CONTINUUM_AI_BASE_URL") or "").strip()
        return val or None

    def resolved_ai_model(self) -> str | None:
        val = (self.ai_model or os.environ.get("CONTINUUM_AI_MODEL") or "").strip()
        return val or None

    def has_ai_backend(self) -> bool:
        return bool(self.resolved_ai_command() or (self.resolved_ai_base_url() and self.resolved_ai_model()))

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "sync_enabled": self.sync_enabled,
            "data_dir": str(self.data_dir),
            "generated_dir": str(self.generated_dir),
            "sources": list(self.sources),
            "account": self.account,
            "scope": self.scope,
            "project_ids": list(self.project_ids),
            "handwritten_dir": str(self.handwritten_dir) if self.handwritten_dir else None,
            "repository_root": str(self.repository_root) if self.repository_root else None,
            "chatgpt_inbox_dir": str(self.chatgpt_inbox_dir) if self.chatgpt_inbox_dir else None,
            "timeline_axis": self.timeline_axis,
            "display_timezone": self.display_timezone,
            "schedule_interval_minutes": self.schedule_interval_minutes,
            "schedule_on_logon": self.schedule_on_logon,
            "ai_daily_first": self.ai_daily_first,
            "ai_base_url": self.ai_base_url,
            "ai_model": self.ai_model,
            "ai_command": self.ai_command,
            "auto_backup_daily": self.auto_backup_daily,
            "backup_keep": self.backup_keep,
            "backup_retention_days": self.backup_retention_days,
        }


def _normalize_sources(raw: Iterable[str] | None) -> tuple[str, ...]:
    if raw is None:
        return DEFAULT_LOCAL_SOURCES
    result: list[str] = []
    seen: set[str] = set()
    for item in raw:
        text = str(item).strip()
        if not text:
            continue
        if text.casefold() in {"all", "local"}:
            for src in DEFAULT_LOCAL_SOURCES:
                if src not in seen:
                    seen.add(src)
                    result.append(src)
            continue
        norm = normalize_source(text)
        if norm not in seen:
            seen.add(norm)
            result.append(norm)
    return tuple(result) if result else DEFAULT_LOCAL_SOURCES


def _opt_path(value: Any) -> Path | None:
    if value is None:
        return None
    text = str(value).strip()
    return Path(text).expanduser() if text else None


def load_sync_config(
    data_dir: Path | str | None = None,
    *,
    overrides: Mapping[str, Any] | None = None,
) -> SyncConfig:
    """加载同步配置（文件不存在时返回合理默认值），并应用命令行覆盖项。"""

    root = Path(data_dir).expanduser() if data_dir is not None else default_data_dir()
    path = config_file_path(root)
    raw: dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                raw = loaded
        except (OSError, ValueError):
            raw = {}

    merged = dict(raw)
    if overrides:
        for key, value in overrides.items():
            if value is not None:
                merged[key] = value

    effective_data_dir = Path(str(merged.get("data_dir") or root)).expanduser()
    if merged.get("generated_dir"):
        effective_generated_dir = Path(str(merged["generated_dir"])).expanduser()
    else:
        env_gen = os.environ.get("CONTINUUM_OBSIDIAN_GENERATED_DIR") or os.environ.get("CONTINUUM_OBSIDIAN_DIR")
        effective_generated_dir = Path(env_gen).expanduser() if env_gen else (
            effective_data_dir / "obsidian" if data_dir is not None else default_generated_dir()
        )

    interval = int(merged.get("schedule_interval_minutes", DEFAULT_SCHEDULE_INTERVAL_MINUTES))
    if interval < 1:
        raise ValueError("schedule_interval_minutes 必须大于等于 1")

    timeline_axis = str(merged.get("timeline_axis") or "event").strip().casefold()
    if timeline_axis not in {"event", "message"}:
        raise ValueError("timeline_axis 必须是 event 或 message")

    project_ids = tuple(
        str(p).strip() for p in (merged.get("project_ids") or ()) if str(p).strip()
    )
    scope = str(merged.get("scope") or ("project_allowlist" if project_ids else "all")).strip()

    return SyncConfig(
        data_dir=effective_data_dir,
        generated_dir=effective_generated_dir,
        sync_enabled=bool(merged.get("sync_enabled", True)),
        sources=_normalize_sources(merged.get("sources")),
        account=str(merged.get("account") or os.environ.get("CONTINUUM_ACCOUNT", "local")),
        scope=scope,
        project_ids=project_ids,
        handwritten_dir=_opt_path(merged.get("handwritten_dir") or os.environ.get("CONTINUUM_OBSIDIAN_HANDWRITTEN_DIR")),
        repository_root=_opt_path(merged.get("repository_root") or os.environ.get("CONTINUUM_REPOSITORY_ROOT")),
        chatgpt_inbox_dir=_opt_path(merged.get("chatgpt_inbox_dir")),
        timeline_axis=timeline_axis,
        display_timezone=(str(merged.get("display_timezone")).strip() if merged.get("display_timezone") else None),
        schedule_interval_minutes=interval,
        schedule_on_logon=bool(merged.get("schedule_on_logon", True)),
        ai_daily_first=bool(merged.get("ai_daily_first", True)),
        ai_base_url=(str(merged.get("ai_base_url")).strip() if merged.get("ai_base_url") else None),
        ai_model=(str(merged.get("ai_model")).strip() if merged.get("ai_model") else None),
        ai_command=(str(merged.get("ai_command")).strip() if merged.get("ai_command") else None),
        auto_backup_daily=bool(merged.get("auto_backup_daily", False)),
        backup_keep=max(1, int(merged.get("backup_keep", 7))),
        backup_retention_days=max(1, int(merged.get("backup_retention_days", 30))),
    )


def save_sync_config(config: SyncConfig) -> Path:
    """以原子替换方式持久化同步配置文件。"""

    path = config_file_path(config.data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(config.to_dict(), ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".sync-config-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        if os.path.exists(tmp_name):
            try:
                os.remove(tmp_name)
            except OSError:
                pass
        raise
    return path
