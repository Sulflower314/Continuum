"""只读证据查询，避免记忆网关获得证据库写权限。"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Iterable


class EvidenceReader:
    def __init__(self, database: Path | str) -> None:
        self.database = Path(database)
        self.connection: sqlite3.Connection | None = None

    def __enter__(self) -> "EvidenceReader":
        self.open()
        return self

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> None:
        self.close()

    def open(self) -> None:
        if not self.database.exists():
            raise FileNotFoundError(self.database)
        uri = f"{self.database.resolve().as_uri()}?mode=ro"
        self.connection = sqlite3.connect(uri, uri=True, timeout=10)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA query_only = ON")

    def close(self) -> None:
        if self.connection is not None:
            self.connection.close()
            self.connection = None

    def _db(self) -> sqlite3.Connection:
        if self.connection is None:
            raise RuntimeError("EvidenceReader 尚未打开")
        return self.connection

    def search_messages(
        self,
        query: str,
        *,
        source: str | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
        time_kind: str = "event",
        allowed_scopes: Iterable[str] = (),
        limit: int = 10,
    ) -> list[dict[str, object]]:
        if time_kind not in {"event", "message"}:
            raise ValueError("time_kind 必须是 event 或 message")
        scopes = tuple(allowed_scopes)
        if not scopes:
            return []
        time_column = f"{time_kind}_time"
        conditions = [f"messages.{time_column} IS NOT NULL"] if start_time or end_time else []
        parameters: list[object] = []
        if source is not None:
            conditions.append("messages.source = ?")
            parameters.append(source)
        if start_time is not None:
            conditions.append(f"messages.{time_column} >= ?")
            parameters.append(start_time)
        if end_time is not None:
            conditions.append(f"messages.{time_column} <= ?")
            parameters.append(end_time)
        scope_sql, scope_values = _scope_sql(scopes)
        conditions.append(scope_sql)
        parameters.extend(scope_values)
        if query:
            fts_conditions = ["messages_fts MATCH ?", *conditions]
            fts_values = [query, *parameters]
            try:
                rows = self._db().execute(
                    f"""
                    SELECT messages.evidence_id, messages.source, messages.workspace, messages.session_id,
                        messages.role, messages.event_time, messages.event_time_raw, messages.current_version,
                        messages_fts.content
                    FROM messages_fts JOIN messages ON messages.fts_rowid = messages_fts.rowid
                    WHERE {' AND '.join(fts_conditions)}
                    ORDER BY messages.{time_column} IS NULL, messages.{time_column}, messages.evidence_id LIMIT ?
                    """,
                    [*fts_values, limit],
                ).fetchall()
            except sqlite3.OperationalError:
                rows = []
            if len(rows) >= limit:
                return [_evidence_result(row) for row in rows[:limit]]
        like_conditions = ["message_versions.content LIKE ? ESCAPE '\\'", *conditions]
        escaped_query = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like_values = [f"%{escaped_query}%", *parameters]
        rows = self._db().execute(
            f"""
            SELECT messages.evidence_id, messages.source, messages.workspace, messages.session_id,
                messages.role, messages.event_time, messages.event_time_raw, messages.current_version,
                message_versions.content
            FROM messages JOIN message_versions ON message_versions.evidence_id = messages.evidence_id
                AND message_versions.version = messages.current_version
            WHERE {' AND '.join(like_conditions)}
            ORDER BY messages.{time_column} IS NULL, messages.{time_column}, messages.evidence_id LIMIT ?
            """,
            [*like_values, limit],
        ).fetchall()
        return [_evidence_result(row) for row in rows[:limit]]

    def get_evidence(self, evidence_id: str, *, version: int | None = None, allowed_scopes: Iterable[str] = ()) -> dict[str, object] | None:
        scopes = tuple(allowed_scopes)
        if not scopes:
            return None
        scope_sql, scope_values = _scope_sql(scopes)
        row = self._db().execute(
            f"""
            SELECT messages.evidence_id, messages.source, messages.workspace, messages.session_id,
                messages.role, messages.event_time, messages.event_time_raw, messages.current_version,
                message_versions.version, message_versions.content, message_versions.message_time,
                message_versions.message_time_raw
            FROM messages JOIN message_versions ON message_versions.evidence_id = messages.evidence_id
            WHERE messages.evidence_id = ? AND {scope_sql}
              AND message_versions.version = COALESCE(?, messages.current_version)
            """,
            [evidence_id, *scope_values, version],
        ).fetchone()
        return None if row is None else _evidence_result(row, include_version=True)

    def list_messages(
        self,
        *,
        role: str | None = "user",
        source: str | None = None,
        allowed_scopes: Iterable[str] = (),
        limit: int = 50,
    ) -> list[dict[str, object]]:
        scopes = tuple(allowed_scopes)
        if not scopes or limit <= 0:
            return []
        conditions: list[str] = []
        parameters: list[object] = []
        if role is not None:
            conditions.append("messages.role = ?")
            parameters.append(role)
        if source is not None:
            conditions.append("messages.source = ?")
            parameters.append(source)
        scope_sql, scope_values = _scope_sql(scopes)
        conditions.append(scope_sql)
        parameters.extend(scope_values)
        rows = self._db().execute(
            f"""
            SELECT messages.evidence_id, messages.source, messages.workspace, messages.session_id,
                messages.role, messages.event_time, messages.event_time_raw, messages.current_version,
                message_versions.version, message_versions.content, message_versions.message_time,
                message_versions.message_time_raw
            FROM messages JOIN message_versions ON message_versions.evidence_id = messages.evidence_id
                AND message_versions.version = messages.current_version
            WHERE {' AND '.join(conditions)}
            ORDER BY messages.event_time IS NULL, messages.event_time DESC, messages.imported_at DESC, messages.evidence_id
            LIMIT ?
            """,
            [*parameters, limit],
        ).fetchall()
        return [_evidence_result(row, include_version=True) for row in rows]


def _scope_sql(scopes: tuple[str, ...]) -> tuple[str, list[str]]:
    clauses: list[str] = []
    values: list[str] = []
    for scope in scopes:
        if scope == "personal":
            clauses.append("messages.workspace = ''")
        elif scope == "*":
            return "1 = 1", []
        elif scope.startswith("project:"):
            clauses.append("messages.workspace = ?")
            values.append(scope.removeprefix("project:"))
    return ("(" + " OR ".join(clauses) + ")") if clauses else "0 = 1", values


def _evidence_result(row: sqlite3.Row, *, include_version: bool = False) -> dict[str, object]:
    result: dict[str, object] = {
        "evidence_id": row["evidence_id"],
        "source": row["source"],
        "scope": f"project:{row['workspace']}" if row["workspace"] else "personal",
        "session_id": row["session_id"],
        "role": row["role"],
        "content": row["content"],
        "event_time": row["event_time"],
        "event_time_raw": row["event_time_raw"],
    }
    if include_version:
        result["version"] = int(row["version"])
        result["current_version"] = int(row["current_version"])
        result["message_time"] = row["message_time"]
        result["message_time_raw"] = row["message_time_raw"]
    return result
