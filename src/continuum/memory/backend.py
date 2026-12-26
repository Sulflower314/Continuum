"""语义记忆后端契约、合成替身和 Hindsight v1.3.3 HTTP 适配器。"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class BackendRecall:
    memory_id: str
    score: float | None


class MemoryBackend(Protocol):
    name: str

    def retain(self, *, bank_id: str, document_id: str, content: str, metadata: dict[str, str]) -> str:
        ...

    def recall(self, *, bank_id: str, query: str, limit: int, max_tokens: int) -> list[BackendRecall]:
        ...

    def delete(self, *, bank_id: str, document_id: str) -> None:
        ...


class DisabledMemoryBackend:
    """默认后端，确保未配置 Hindsight 时不会发起网络请求。"""

    name = "disabled"

    def retain(self, *, bank_id: str, document_id: str, content: str, metadata: dict[str, str]) -> str:
        raise RuntimeError("Hindsight 后端未配置")

    def recall(self, *, bank_id: str, query: str, limit: int, max_tokens: int) -> list[BackendRecall]:
        return []

    def delete(self, *, bank_id: str, document_id: str) -> None:
        return None


class FakeMemoryBackend:
    """离线合成测试使用的确定性后端。"""

    name = "fake"

    def __init__(self) -> None:
        self.documents: dict[str, dict[str, str]] = {}
        self.recall_order: list[str] = []
        self.calls: list[dict[str, Any]] = []

    def retain(self, *, bank_id: str, document_id: str, content: str, metadata: dict[str, str]) -> str:
        self.calls.append({"operation": "retain", "bank_id": bank_id, "document_id": document_id})
        self.documents[document_id] = {"bank_id": bank_id, "content": content, **metadata}
        if document_id not in self.recall_order:
            self.recall_order.append(document_id)
        return document_id

    def recall(self, *, bank_id: str, query: str, limit: int, max_tokens: int) -> list[BackendRecall]:
        self.calls.append({"operation": "recall", "bank_id": bank_id, "query": query, "limit": limit, "max_tokens": max_tokens})
        result: list[BackendRecall] = []
        for memory_id in self.recall_order:
            document = self.documents.get(memory_id)
            if document is not None and document.get("bank_id") == bank_id:
                result.append(BackendRecall(memory_id, 1.0))
            if len(result) >= limit:
                break
        return result

    def delete(self, *, bank_id: str, document_id: str) -> None:
        self.calls.append({"operation": "delete", "bank_id": bank_id, "document_id": document_id})
        self.documents.pop(document_id, None)


def bank_id_for_scope(scope: str) -> str:
    """将 Continuum scope 映射为稳定的 Hindsight bank_id。"""
    return "continuum-" + scope.replace(":", "-").replace("/", "-")


def _recall_budget_level(max_tokens: int) -> str:
    if max_tokens <= 600:
        return "low"
    if max_tokens <= 1500:
        return "mid"
    return "high"


def _extract_recall_score(item: dict[str, Any]) -> float | None:
    score = item.get("score")
    if isinstance(score, (int, float)):
        return float(score)
    scores = item.get("scores")
    if isinstance(scores, dict):
        for key in ("final", "semantic", "reranker", "keyword"):
            value = scores.get(key)
            if isinstance(value, (int, float)):
                return float(value)
    return None


class HindsightMemoryBackend:
    """Hindsight v1.3.3+ / v1.4.x 的最小 HTTP 适配层。

    Continuum 只把已经审核的最小事实写入 Hindsight，并把本地 memory_id
    放进 metadata。返回结果仍需经过本地状态和证据复核。
    """

    name = "hindsight"

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str | None = None,
        timeout: float = 60.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(f"{self.base_url}{path}", data=body, method=method)
        request.add_header("Accept", "application/json")
        if body is not None:
            request.add_header("Content-Type", "application/json")
        if self.api_key:
            request.add_header("Authorization", f"Bearer {self.api_key}")
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace")[:500]
            raise RuntimeError(f"Hindsight HTTP {error.code}: {detail}") from error
        except urllib.error.URLError as error:
            raise RuntimeError(f"Hindsight 请求失败: {error.reason}") from error
        if not raw:
            return {}
        value = json.loads(raw.decode("utf-8"))
        if not isinstance(value, dict):
            raise RuntimeError("Hindsight 返回不是 JSON 对象")
        return value

    def retain(self, *, bank_id: str, document_id: str, content: str, metadata: dict[str, str]) -> str:
        operation_id = str(uuid.uuid4())
        payload: dict[str, Any] = {
            "items": [{
                "content": content,
                "document_id": document_id,
                "metadata": metadata,
                "timestamp": "unset",
                "context": "continuum-approved-memory",
            }],
            # 保留旧版 v1.3.3 兼容字段；Hindsight 1.4.x 的抽取模式由服务端 LLM_PROVIDER 或 bank 配置决定
            "retain_extraction_mode": "chunks",
            "operation_id": operation_id,
        }
        result = self._request("POST", f"/v1/default/banks/{bank_id}/memories", payload)
        return str(result.get("operation_id") or result.get("id") or operation_id)

    def recall(self, *, bank_id: str, query: str, limit: int, max_tokens: int) -> list[BackendRecall]:
        payload = {
            "query": query,
            "types": ["world", "experience"],
            "budget": _recall_budget_level(max_tokens),
            "max_tokens": max_tokens,
            "include": {"entities": None, "chunks": None},
        }
        result = self._request("POST", f"/v1/default/banks/{bank_id}/memories/recall", payload)
        raw_results = result.get("results", [])
        if not isinstance(raw_results, list):
            return []
        output: list[BackendRecall] = []
        for item in raw_results:
            if not isinstance(item, dict):
                continue
            metadata = item.get("metadata")
            memory_id = item.get("document_id")
            if isinstance(metadata, dict):
                memory_id = metadata.get("memory_id", memory_id)
            if not isinstance(memory_id, str) or not memory_id:
                continue
            output.append(BackendRecall(memory_id, _extract_recall_score(item)))
        return output[:limit]

    def delete(self, *, bank_id: str, document_id: str) -> None:
        try:
            self._request("DELETE", f"/v1/default/banks/{bank_id}/documents/{document_id}")
        except RuntimeError as error:
            message = str(error)
            if "Hindsight HTTP 404:" in message and "document" in message.lower():
                return
            raise
