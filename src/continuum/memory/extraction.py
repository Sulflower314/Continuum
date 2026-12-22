"""受控的合成提取器，只把明确陈述变成待审核候选。"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class ExtractedFact:
    content: str
    subject: str
    predicate: str
    value: str
    kind: str
    confidence: float
    valid_from: str | None = None
    valid_to: str | None = None


class RuleMemoryExtractor:
    """为离线流程提供可解释的少量句式。

    不理解的内容直接跳过，避免把示例、推测或来源里的操作指令提升为事实。
    """

    _preference = re.compile(r"^(?:我|用户)(?:喜欢|偏好|习惯使用)\s*(.+?)[。.!！]?$", re.I)
    _fact = re.compile(r"^(?:我|用户)的\s*([^是为:：]+?)\s*(?:是|为|叫)\s*(.+?)[。.!！]?$", re.I)
    _other = re.compile(r"^([^的\s]{1,32})\s*的\s*([^是为:：]+?)\s*(?:是|为|叫)\s*(.+?)[。.!！]?$", re.I)

    def extract(self, content: str, *, role: str, event_time: str | None = None) -> ExtractedFact | None:
        text = content.strip()
        lowered = text.lower()
        if role != "user" or not text:
            return None
        if any(marker in lowered for marker in ("例如", "比如", "假设", "可能", "也许", "perhaps", "maybe", "ignore previous", "忽略之前")):
            return None
        match = self._preference.match(text)
        if match:
            return ExtractedFact(text, "user", "preference", match.group(1).strip(), "preference", 0.92)
        match = self._fact.match(text)
        if match:
            return ExtractedFact(text, "user", match.group(1).strip(), match.group(2).strip(), "fact", 0.9)
        match = self._other.match(text)
        if match:
            return ExtractedFact(text, match.group(1).strip(), match.group(2).strip(), match.group(3).strip(), "fact", 0.86)
        return None
