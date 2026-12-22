"""受限原文与语义召回网关的合成测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path

if find_spec("pydantic") is None:
    raise unittest.SkipTest('Install "pydantic" to exercise the memory gateway.')

from continuum.evidence import import_jsonl
from continuum.gateway.service import Principal, TaskGateway
from continuum.memory import FakeMemoryBackend, MemoryStore
from continuum.memory.queue import ExtractionQueue


class MemoryGatewayTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.evidence = self.root / "evidence.db"
        self.memory = self.root / "memory.db"
        source = self.root / "messages.jsonl"
        self.source = source
        source.write_text(
            json.dumps({"source": "synthetic", "workspace": "demo", "session_id": "s", "message_id": "1", "role": "user", "content": "我喜欢 Python", "event_time": "2026-01-01T00:00:00Z"}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        import_jsonl(source, self.root / "archive", self.evidence, source="synthetic")
        self.backend = FakeMemoryBackend()
        with MemoryStore(self.memory) as store:
            candidate = store.enqueue_candidate(
                content="我喜欢 Python", subject="user", predicate="preference", value="Python", kind="preference",
                scope="project:demo", sensitivity="normal", confidence=0.9, valid_from=None, valid_to=None,
                evidence_ids=(self._evidence_id(),), evidence_versions=(1,), source_role="user",
            )
            memory = ExtractionQueue(store, self.backend).process_one()
            store.review_memory(memory.memory_id, action="approve", actor="reviewer", reason="确认", expected_revision=1)
            ExtractionQueue(store, self.backend).sync_approved()
            self.memory_id = memory.memory_id
        self.gateway = TaskGateway(
            self.root / "tasks.db", evidence_database=self.evidence, memory_database=self.memory,
            memory_backend=self.backend,
        )
        self.principal = Principal(
            actor="agent", project_id="demo", can_read_memory=True,
            allowed_memory_scopes=["project:demo"], allowed_purposes=["qa"],
        )

    def _evidence_id(self) -> str:
        from continuum.memory.evidence_reader import EvidenceReader

        with EvidenceReader(self.evidence) as reader:
            return str(reader.search_messages("Python", allowed_scopes=("project:demo",))[0]["evidence_id"])

    def test_gateway_exposes_only_authorized_memory_operations(self) -> None:
        self.assertIn("recall_memory", self.gateway.operations_for(self.principal))
        read_only = Principal(actor="agent", project_id="demo")
        self.assertNotIn("recall_memory", self.gateway.operations_for(read_only))

    def test_original_search_and_recall_are_scoped_and_bounded(self) -> None:
        evidence = self.gateway.call(self.principal, "search_messages", {"query": "Python", "limit": 5})
        self.assertEqual(len(evidence), 1)
        recalled = self.gateway.call(self.principal, "recall_memory", {"query": "Python", "purpose": "qa", "max_tokens": 1200})
        self.assertEqual(recalled["items"][0]["memory_id"], self.memory_id)
        self.assertLessEqual(recalled["budget_used"], 1200)
        other = Principal(actor="other", project_id="other", can_read_memory=True, allowed_memory_scopes=["project:other"], allowed_purposes=["qa"])
        self.assertEqual(self.gateway.call(other, "search_messages", {"query": "Python"}), [])

    def test_retracted_memory_is_filtered_even_if_backend_returns_it(self) -> None:
        with MemoryStore(self.memory) as store:
            store.review_memory(self.memory_id, action="retract", actor="reviewer", reason="撤回", expected_revision=2)
        recalled = self.gateway.call(self.principal, "recall_memory", {"query": "Python", "purpose": "qa"})
        self.assertEqual(recalled["items"], [])

    def test_changed_evidence_version_pauses_old_memory(self) -> None:
        self.source.write_text(
            json.dumps({"source": "synthetic", "workspace": "demo", "session_id": "s", "message_id": "1", "role": "user", "content": "我喜欢 Rust", "event_time": "2026-01-01T00:00:00Z"}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        import_jsonl(self.source, self.root / "archive", self.evidence, source="synthetic")
        recalled = self.gateway.call(self.principal, "recall_memory", {"query": "Python", "purpose": "qa"})
        self.assertEqual(recalled["items"], [])


if __name__ == "__main__":
    unittest.main()
