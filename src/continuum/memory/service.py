"""受限原文查询和语义召回服务。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from .backend import DisabledMemoryBackend, MemoryBackend
from .evidence_reader import EvidenceReader
from .models import RecallItem
from .store import MemoryNotFoundError, MemoryStore


Identifier = Annotated[str, StringConstraints(min_length=1, max_length=256)]
Query = Annotated[str, StringConstraints(min_length=1, max_length=2000)]
Limit = Annotated[int, Field(ge=1, le=100)]


class MemoryInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class SearchMessages(MemoryInput):
    query: str = Field(max_length=2000)
    source: str | None = Field(default=None, max_length=256)
    start_time: str | None = Field(default=None, max_length=64)
    end_time: str | None = Field(default=None, max_length=64)
    time_kind: str = Field(default="event", pattern="^(event|message)$")
    scope: Identifier | None = None
    limit: Limit = 10


class GetEvidence(MemoryInput):
    evidence_id: Identifier
    version: int | None = Field(default=None, ge=1, le=2**31 - 1)
    scope: Identifier | None = None


class RecallMemory(MemoryInput):
    query: Query
    purpose: str = Field(pattern="^(task_handoff|qa|history_review)$")
    subject_id: str | None = Field(default=None, max_length=256)
    scope: Identifier | None = None
    as_of: str | None = Field(default=None, max_length=64)
    limit: Limit = 5
    max_tokens: int = Field(default=1200, ge=1, le=4000)


@dataclass(frozen=True)
class MemoryOperation:
    schema: type[MemoryInput]
    description: str
    writes: bool = False


MEMORY_OPERATIONS = {
    "search_messages": MemoryOperation(SearchMessages, "Search authorized original evidence messages."),
    "get_evidence": MemoryOperation(GetEvidence, "Read one authorized evidence message and its time/version metadata."),
    "recall_memory": MemoryOperation(RecallMemory, "Recall approved semantic memories within the caller scope and token budget."),
}

PURPOSE_BUDGETS = {
    "task_handoff": (3, 600),
    "qa": (5, 1200),
    "history_review": (15, 4000),
}


class MemoryAccessError(Exception):
    pass


class MemoryUnavailableError(Exception):
    pass


class MemoryService:
    def __init__(self, *, evidence_database: Any, memory_database: Any, backend: MemoryBackend | None = None) -> None:
        self.evidence_database = evidence_database
        self.memory_database = memory_database
        self.backend = backend or DisabledMemoryBackend()

    def call(self, principal: Any, name: str, values: dict[str, Any]) -> Any:
        if name not in MEMORY_OPERATIONS:
            raise KeyError(name)
        if not getattr(principal, "can_read_memory", False):
            raise MemoryAccessError("此身份没有语义记忆读取权限")
        if name == "search_messages":
            return self.search_messages(principal, values)
        if name == "get_evidence":
            return self.get_evidence(principal, values)
        return self.recall_memory(principal, values)

    def search_messages(self, principal: Any, values: dict[str, Any]) -> list[dict[str, object]]:
        scopes = self._scopes(principal, values.get("scope"))
        with EvidenceReader(self.evidence_database) as reader:
            return reader.search_messages(
                values["query"], source=values.get("source"), start_time=values.get("start_time"),
                end_time=values.get("end_time"), time_kind=values.get("time_kind", "event"),
                allowed_scopes=scopes, limit=values.get("limit", 10),
            )

    def get_evidence(self, principal: Any, values: dict[str, Any]) -> dict[str, object]:
        scopes = self._scopes(principal, values.get("scope"))
        with EvidenceReader(self.evidence_database) as reader:
            result = reader.get_evidence(values["evidence_id"], version=values.get("version"), allowed_scopes=scopes)
        if result is None:
            raise MemoryAccessError("证据不存在或当前身份无权查阅")
        return result

    def recall_memory(self, principal: Any, values: dict[str, Any]) -> dict[str, object]:
        purpose = values["purpose"]
        allowed_purposes = tuple(getattr(principal, "allowed_purposes", ()) or ())
        if purpose not in allowed_purposes:
            raise MemoryAccessError("此身份没有该用途的语义召回权限")
        if isinstance(self.backend, DisabledMemoryBackend):
            raise MemoryUnavailableError("Hindsight 语义召回未配置")
        requested_limit, requested_budget = PURPOSE_BUDGETS[purpose]
        limit = min(values.get("limit", requested_limit), requested_limit)
        budget = min(values.get("max_tokens", requested_budget), requested_budget)
        scopes = self._scopes(principal, values.get("scope"))
        if scopes == ("*",):
            with MemoryStore(self.memory_database) as store:
                scopes = store.list_scopes()
        backend_rows = []
        for scope in scopes:
            bank_id = _bank_for_scope(scope)
            backend_rows.extend(self.backend.recall(bank_id=bank_id, query=values["query"], limit=limit, max_tokens=budget))
        seen: set[str] = set()
        memories = []
        with MemoryStore(self.memory_database) as store, EvidenceReader(self.evidence_database) as reader:
            for row in backend_rows:
                if row.memory_id in seen:
                    continue
                seen.add(row.memory_id)
                try:
                    memory = store.get_memory(row.memory_id)
                except MemoryNotFoundError:
                    continue
                if memory.status.value != "approved" or memory.scope not in scopes:
                    continue
                if memory.sensitivity == "restricted" and not getattr(principal, "can_read_restricted", False):
                    continue
                if values.get("subject_id") and memory.subject != values["subject_id"]:
                    continue
                if values.get("as_of") and not _valid_at(memory.valid_from, memory.valid_to, values["as_of"]):
                    continue
                if not _evidence_versions_current(reader, memory):
                    continue
                memories.append(RecallItem(
                    memory_id=memory.memory_id, content=memory.content, subject=memory.subject,
                    kind=memory.kind, scope=memory.scope, sensitivity=memory.sensitivity,
                    confidence=memory.confidence, valid_from=memory.valid_from, valid_to=memory.valid_to,
                    evidence_ids=memory.evidence_ids, backend_score=row.score,
                ))
        memories.sort(key=lambda item: (-(item.backend_score or 0), -item.confidence, item.memory_id))
        selected: list[RecallItem] = []
        used = 0
        for item in memories[:limit]:
            cost = _estimate_tokens(item.to_dict())
            if selected and used + cost > budget:
                break
            if not selected and cost > budget:
                cost = budget
            selected.append(RecallItem(**{**item.__dict__, "token_cost": cost}))
            used += cost
        return {
            "backend": self.backend.name,
            "items": [item.to_dict() for item in selected],
            "truncated": len(selected) < len(memories),
            "budget_used": used,
            "budget_limit": budget,
            "budget_unit": "estimated_utf8_tokens",
        }

    @staticmethod
    def _scopes(principal: Any, requested: str | None) -> tuple[str, ...]:
        allowed = tuple(getattr(principal, "allowed_memory_scopes", ()) or ())
        if requested is not None:
            if requested not in allowed and "*" not in allowed:
                raise MemoryAccessError("当前身份无权访问该 scope")
            return (requested,)
        return allowed


def _bank_for_scope(scope: str) -> str:
    return "continuum-" + scope.replace(":", "-").replace("/", "-")


def _valid_at(start: str | None, end: str | None, point: str) -> bool:
    return (start is None or start <= point) and (end is None or point <= end)


def _evidence_versions_current(reader: EvidenceReader, memory: Any) -> bool:
    for evidence_id, version in zip(memory.evidence_ids, memory.evidence_versions):
        evidence = reader.get_evidence(evidence_id, allowed_scopes=(memory.scope,))
        if evidence is None or evidence["current_version"] != version:
            return False
    return True


def _estimate_tokens(value: object) -> int:
    encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return max(1, (len(encoded) + 3) // 4)
