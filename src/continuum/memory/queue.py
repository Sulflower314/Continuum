"""候选提取队列和审核后同步到语义后端的编排。"""

from __future__ import annotations

from collections.abc import Callable

from .backend import MemoryBackend, bank_id_for_scope
from .models import CandidateStatus, MemoryStatus, SemanticMemory
from .store import MemoryStore


class ExtractionQueue:
    def __init__(self, store: MemoryStore, backend: MemoryBackend, *, bank_for_scope: Callable[[str], str] | None = None) -> None:
        self.store = store
        self.backend = backend
        self.bank_for_scope = bank_for_scope or bank_id_for_scope

    def process_one(self) -> SemanticMemory | None:
        candidate = self.store.claim_next_candidate()
        if candidate is None:
            return None
        try:
            memory = self.store.create_memory_from_candidate(candidate.candidate_id)
        except Exception as error:
            self.store.finish_candidate(candidate.candidate_id, status=CandidateStatus.FAILED, error=str(error)[:500])
            raise
        return memory

    def process_all(self, limit: int = 100) -> list[SemanticMemory]:
        memories: list[SemanticMemory] = []
        for _ in range(limit):
            memory = self.process_one()
            if memory is None:
                break
            memories.append(memory)
        return memories

    def sync_approved(self, limit: int = 100) -> list[SemanticMemory]:
        synced: list[SemanticMemory] = []
        for job in self.store.sync_jobs("queued"):
            if job["action"] != "retain" or len(synced) >= limit:
                continue
            memory = self.store.get_memory(str(job["memory_id"]))
            if memory.status != MemoryStatus.APPROVED or memory.hindsight_ref:
                continue
            if memory.sensitivity == "restricted":
                self.store.mark_sync_job(str(job["job_id"]), "blocked")
                continue
            bank_id = self.bank_for_scope(memory.scope)
            reference = self.backend.retain(
                bank_id=bank_id,
                document_id=memory.memory_id,
                content=memory.content,
                metadata={
                    "memory_id": memory.memory_id,
                    "scope": memory.scope,
                    "sensitivity": memory.sensitivity,
                    "revision": str(memory.revision),
                },
            )
            synced.append(self.store.set_hindsight_ref(memory.memory_id, expected_revision=memory.revision, hindsight_ref=reference))
        return synced

    def delete_retracted(self, limit: int = 100) -> int:
        deleted = 0
        for job in self.store.sync_jobs("queued"):
            if job["action"] != "delete" or deleted >= limit:
                continue
            memory = self.store.get_memory(str(job["memory_id"]))
            if memory.status == MemoryStatus.APPROVED:
                self.store.mark_sync_job(str(job["job_id"]), "cancelled")
                continue
            self.backend.delete(bank_id=self.bank_for_scope(memory.scope), document_id=memory.memory_id)
            self.store.mark_sync_job(str(job["job_id"]), "succeeded")
            deleted += 1
        return deleted
