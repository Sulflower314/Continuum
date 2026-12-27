"""时间线月报与会话的 AI 增量摘要缓存与通用模型适配器。

严格遵守 Continuum 数据边界：
- AI 输出仅用于「AI 语义提炼（非原始证据）」分区，绝不写入事实库或篡改原始证据；
- 每条要点绑定 evidence_ids 供回查；未提供有效证据 ID 时显式标记为 unverified；
- 基于证据指纹做增量缓存，证据未变时不重复调用模型；
- 默认离线运行；仅在显式启用 `--ai-summary` 且配置了通用模型接口或外部命令时才发起外部调用，
  未配置或调用失败时自动降级为离线确定性摘要。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import sqlite3
import subprocess
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence


PROMPT_VERSION = "timeline-ai-v2"
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


@dataclass(frozen=True)
class AISummaryBundle:
    """一次时间线报告的 AI 提炼结果（或离线降级结果）。"""

    mode: str  # "ai_cached" | "ai_generated" | "offline_deterministic"
    model: str
    overview: str
    highlights: tuple[dict[str, Any], ...]
    session_titles: Mapping[str, str]
    fallback_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "model": self.model,
            "overview": self.overview,
            "highlights": list(self.highlights),
            "session_titles": dict(self.session_titles),
            "fallback_reason": self.fallback_reason,
        }


def ensure_ai_cache_schema(connection: sqlite3.Connection) -> None:
    """在 timeline.db 中追加 AI 增量摘要缓存表（不改动旧表结构）。"""

    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS ai_summary_cache (
            cache_key TEXT PRIMARY KEY,
            summary_kind TEXT NOT NULL,
            subject_key TEXT NOT NULL,
            model TEXT NOT NULL,
            prompt_version TEXT NOT NULL,
            content_json TEXT NOT NULL,
            evidence_ids_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    connection.commit()


def build_offline_summary(
    *,
    label: str,
    sessions: Sequence[Mapping[str, Any]],
    task_events: Sequence[Mapping[str, Any]],
    total_messages: int,
    active_days: int,
    fallback_reason: str | None = None,
) -> AISummaryBundle:
    """无模型或调用失败时的确定性离线降级摘要（零幻觉、纯基于已有字段）。"""

    workspace_counts: dict[str, int] = {}
    session_titles: dict[str, str] = {}
    for session in sessions:
        ws = str(session.get("workspace_label") or "未指定工作区")
        workspace_counts[ws] = workspace_counts.get(ws, 0) + int(session.get("message_count", 0))
        key = str(session.get("session_key", ""))
        first_prompt = str(session.get("first_user_snippet") or session.get("first_snippet") or "会话记录")
        session_titles[key] = _trim_title(first_prompt, 36)

    top_workspaces = sorted(workspace_counts.items(), key=lambda item: (-item[1], item[0]))[:4]
    ws_text = "、".join(f"{name}（{cnt} 条）" for name, cnt in top_workspaces) if top_workspaces else "暂无工作区记录"
    overview = (
        f"{label} 共记录 {total_messages} 条去重后有效消息，覆盖 {active_days} 个活跃日、"
        f"{len(sessions)} 个会话与 {len(task_events)} 条任务变更。主要活跃工作区：{ws_text}。"
    )
    highlights: list[dict[str, Any]] = []
    for session in sorted(sessions, key=lambda s: (-int(s.get("message_count", 0)), str(s.get("first_local_date", ""))))[:5]:
        ev_ids = list(session.get("sample_evidence_ids", []))[:3]
        highlights.append(
            {
                "title": f"{session.get('workspace_label') or '未指定'}（{session.get('first_local_date')}）",
                "summary": _trim_title(str(session.get("first_user_snippet") or session.get("first_snippet") or ""), 80),
                "evidence_ids": ev_ids,
                "verified": bool(ev_ids),
            }
        )
    return AISummaryBundle(
        mode="offline_deterministic",
        model="deterministic-local",
        overview=overview,
        highlights=tuple(highlights),
        session_titles=session_titles,
        fallback_reason=fallback_reason,
    )


def resolve_timeline_ai_summary(
    connection: sqlite3.Connection,
    *,
    report_key: str,
    label: str,
    timezone_label: str,
    sessions: Sequence[Mapping[str, Any]],
    task_events: Sequence[Mapping[str, Any]],
    total_messages: int,
    active_days: int,
    enable_ai: bool = False,
    ai_base_url: str | None = None,
    ai_model: str | None = None,
    ai_api_key: str | None = None,
    ai_command: str | None = None,
    workdir: Path | None = None,
    timeout_seconds: int = 120,
) -> AISummaryBundle:
    """获取时间线月报与会话的增量缓存 AI 摘要；未配置或失败时安全降级为离线摘要。

    支持两种与具体厂商解耦的调用方式：
    1. 外部命令：`ai_command` 或环境变量 `CONTINUUM_AI_COMMAND`（通过 stdin 或 `{prompt_file}` 接收提示词）；
    2. OpenAI 兼容接口：`ai_base_url` / `CONTINUUM_AI_BASE_URL` + `ai_model` / `CONTINUUM_AI_MODEL`
       （可选 `ai_api_key` / `CONTINUUM_AI_API_KEY`）。
    """

    ensure_ai_cache_schema(connection)
    offline = build_offline_summary(
        label=label,
        sessions=sessions,
        task_events=task_events,
        total_messages=total_messages,
        active_days=active_days,
    )
    if not enable_ai or not sessions:
        return offline

    resolved_command = (ai_command or os.environ.get("CONTINUUM_AI_COMMAND") or "").strip()
    resolved_base_url = (ai_base_url or os.environ.get("CONTINUUM_AI_BASE_URL") or "").strip()
    resolved_model = (ai_model or os.environ.get("CONTINUUM_AI_MODEL") or "").strip()
    resolved_api_key = (ai_api_key if ai_api_key is not None else os.environ.get("CONTINUUM_AI_API_KEY") or "").strip()

    if resolved_command:
        backend_id = f"cmd:{hashlib.sha256(resolved_command.encode('utf-8')).hexdigest()[:12]}"
    elif resolved_base_url and resolved_model:
        backend_id = f"http:{resolved_base_url}|{resolved_model}"
    else:
        return build_offline_summary(
            label=label,
            sessions=sessions,
            task_events=task_events,
            total_messages=total_messages,
            active_days=active_days,
            fallback_reason=(
                "未配置 AI 接口或外部命令（可设置 CONTINUUM_AI_BASE_URL 与 CONTINUUM_AI_MODEL，"
                "或传入 --ai-command / CONTINUUM_AI_COMMAND），已自动降级为离线确定性摘要"
            ),
        )

    valid_evidence_ids = {
        str(eid)
        for session in sessions
        for eid in session.get("sample_evidence_ids", [])
        if str(eid)
    }
    fingerprint_source = {
        "report_key": report_key,
        "timezone": timezone_label,
        "backend": backend_id,
        "prompt_version": PROMPT_VERSION,
        "sessions": [
            {
                "session_key": s.get("session_key"),
                "count": s.get("message_count"),
                "first_eid": (s.get("sample_evidence_ids") or [""])[0],
                "last_eid": (s.get("sample_evidence_ids") or [""])[-1],
            }
            for s in sessions
        ],
        "tasks": [
            {"event_id": t.get("event_id"), "revision": t.get("revision")}
            for t in task_events
        ],
    }
    cache_key = hashlib.sha256(
        json.dumps(fingerprint_source, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()

    cached = connection.execute(
        "SELECT model, content_json FROM ai_summary_cache WHERE cache_key = ?",
        (cache_key,),
    ).fetchone()
    if cached is not None:
        try:
            payload = json.loads(str(cached["content_json"]))
            return _bundle_from_payload(
                payload,
                mode="ai_cached",
                model=str(cached["model"]),
                fallback=offline,
                valid_evidence_ids=valid_evidence_ids,
            )
        except (ValueError, KeyError, TypeError):
            pass

    prompt_text = _build_ai_prompt(
        label=label,
        timezone_label=timezone_label,
        sessions=sessions,
        task_events=task_events,
        total_messages=total_messages,
        active_days=active_days,
    )
    try:
        if resolved_command:
            raw_output, model_used = _invoke_external_command(
                resolved_command,
                prompt_text,
                model_label=resolved_model or "custom-command",
                workdir=workdir,
                timeout_seconds=timeout_seconds,
            )
        else:
            raw_output, model_used = _invoke_openai_compatible(
                resolved_base_url,
                resolved_model,
                prompt_text,
                api_key=resolved_api_key or None,
                timeout_seconds=timeout_seconds,
            )
        parsed = _extract_json_object(raw_output)
        if parsed is None:
            raise ValueError("模型未返回有效 JSON 对象")
        bundle = _bundle_from_payload(
            parsed,
            mode="ai_generated",
            model=model_used,
            fallback=offline,
            valid_evidence_ids=valid_evidence_ids,
        )
    except Exception as error:
        return build_offline_summary(
            label=label,
            sessions=sessions,
            task_events=task_events,
            total_messages=total_messages,
            active_days=active_days,
            fallback_reason=f"AI 提炼调用未成功（{error}），已自动降级为离线确定性摘要",
        )

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    connection.execute(
        """
        INSERT OR REPLACE INTO ai_summary_cache (
            cache_key, summary_kind, subject_key, model, prompt_version,
            content_json, evidence_ids_json, created_at
        ) VALUES (?, 'timeline-monthly', ?, ?, ?, ?, ?, ?)
        """,
        (
            cache_key,
            report_key,
            bundle.model,
            PROMPT_VERSION,
            json.dumps(bundle.to_dict(), ensure_ascii=False, sort_keys=True),
            json.dumps(sorted(valid_evidence_ids), ensure_ascii=False),
            now,
        ),
    )
    connection.commit()
    return bundle


def _build_ai_prompt(
    *,
    label: str,
    timezone_label: str,
    sessions: Sequence[Mapping[str, Any]],
    task_events: Sequence[Mapping[str, Any]],
    total_messages: int,
    active_days: int,
) -> str:
    ranked_sessions = sorted(
        sessions,
        key=lambda s: (-int(s.get("message_count", 0)), str(s.get("first_local_date", ""))),
    )[:30]
    compact_sessions = [
        {
            "session_key": s.get("session_key"),
            "date": s.get("first_local_date"),
            "source": s.get("source"),
            "workspace": s.get("workspace_label"),
            "messages": s.get("message_count"),
            "sample_evidence_ids": list(s.get("sample_evidence_ids", []))[:3],
            "first_user": _trim_title(str(s.get("first_user_snippet") or ""), 140),
            "last_assistant": _trim_title(str(s.get("last_assistant_snippet") or ""), 140),
        }
        for s in ranked_sessions
    ]
    compact_tasks = [
        {
            "task_id": t.get("task_id"),
            "project_id": t.get("project_id"),
            "event_type": t.get("event_type"),
            "reason": _trim_title(str(t.get("reason") or ""), 140),
        }
        for t in task_events[:20]
    ]
    payload = {
        "period_label": label,
        "timezone": timezone_label,
        "total_messages": total_messages,
        "active_days": active_days,
        "total_sessions": len(sessions),
        "top_sessions": compact_sessions,
        "task_events": compact_tasks,
    }
    return (
        "你是个人工作复盘编辑。请严格只根据下面提供的 JSON 证据摘要，输出一段客观、精炼、面向人类阅读的简体中文月度复盘 JSON。\n"
        "硬性要求：\n"
        "1. 绝对不要编造任何 JSON 中没有出现的事实、日期或结论。\n"
        "2. 只输出一个合法的 JSON 对象（可用 ```json 包裹），不要输出额外闲聊。\n"
        "3. 字段格式如下：\n"
        '{\n'
        '  "overview": "2到4句话概括本月主要推进了哪些项目与主题",\n'
        '  "highlights": [\n'
        '    {"title": "主题名称（12字内）", "summary": "具体做了什么或产出（60字内）", "evidence_ids": ["从 sample_evidence_ids 选1-2个"]}\n'
        '  ],\n'
        '  "session_titles": {\n'
        '    "<session_key>": "一句话概括该会话主题（24字内）"\n'
        '  }\n'
        '}\n'
        "4. highlights 最多 6 条，按重要度排序；session_titles 尽量覆盖 top_sessions 中的每个 session_key。\n\n"
        "输入数据：\n"
        + json.dumps(payload, ensure_ascii=False, indent=2)
    )


def _invoke_openai_compatible(
    base_url: str,
    model: str,
    prompt_text: str,
    *,
    api_key: str | None,
    timeout_seconds: int,
) -> tuple[str, str]:
    endpoint = base_url.rstrip("/")
    if not endpoint.endswith("/chat/completions"):
        if endpoint.endswith("/v1"):
            endpoint = f"{endpoint}/chat/completions"
        else:
            endpoint = f"{endpoint}/v1/chat/completions"

    body = json.dumps(
        {
            "model": model,
            "temperature": 0.2,
            "messages": [
                {"role": "user", "content": prompt_text},
            ],
        },
        ensure_ascii=False,
    ).encode("utf-8")
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/json",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    request = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
            raw = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace").strip()[:200]
        raise RuntimeError(f"HTTP {error.code}: {detail}") from error
    except urllib.error.URLError as error:
        raise RuntimeError(f"网络请求失败: {error.reason}") from error

    try:
        envelope = json.loads(raw)
    except json.JSONDecodeError as error:
        raise RuntimeError("模型接口未返回合法 JSON") from error
    choices = envelope.get("choices")
    if not isinstance(choices, list) or not choices:
        raise RuntimeError("模型接口返回缺少 choices")
    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, list):
        content = "\n".join(
            str(part.get("text") or "")
            for part in content
            if isinstance(part, dict)
        )
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError("模型接口返回空内容")
    model_used = str(envelope.get("model") or model)
    return content, model_used


def _parse_command_tokens(command_template: str) -> list[str]:
    tokens = shlex.split(command_template, posix=(os.name != "nt"))
    if os.name == "nt":
        cleaned: list[str] = []
        for token in tokens:
            if len(token) >= 2 and token[0] == token[-1] and token[0] in ('"', "'"):
                cleaned.append(token[1:-1])
            else:
                cleaned.append(token)
        return cleaned
    return tokens


def _invoke_external_command(
    command_template: str,
    prompt_text: str,
    *,
    model_label: str,
    workdir: Path | None,
    timeout_seconds: int,
) -> tuple[str, str]:
    with tempfile.TemporaryDirectory(prefix="continuum-ai-") as temp_dir:
        prompt_file = Path(temp_dir) / "prompt.md"
        prompt_file.write_text(prompt_text, encoding="utf-8")
        tokens = _parse_command_tokens(command_template)
        if not tokens:
            raise ValueError("外部 AI 命令不能为空")
        uses_placeholder = any("{prompt_file}" in token for token in tokens)
        command = [token.replace("{prompt_file}", str(prompt_file)) for token in tokens]
        env = dict(os.environ)
        env.setdefault("PYTHONIOENCODING", "utf-8")
        env.setdefault("PYTHONUTF8", "1")
        flag = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        extra: dict[str, Any] = {"creationflags": flag} if flag else {}
        completed = subprocess.run(
            command,
            input=None if uses_placeholder else prompt_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(workdir) if workdir and workdir.is_dir() else None,
            env=env,
            timeout=timeout_seconds,
            check=False,
            **extra,
        )
        if completed.returncode != 0:
            err_tail = (completed.stderr or completed.stdout or "").strip()[-200:]
            raise RuntimeError(f"external command exit={completed.returncode}: {err_tail}")
        return completed.stdout, model_label


def _extract_json_object(text: str) -> dict[str, Any] | None:
    fence = _JSON_FENCE_RE.search(text)
    candidates = [fence.group(1)] if fence else []
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start : end + 1])
    for candidate in candidates:
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    return None


def _bundle_from_payload(
    payload: Mapping[str, Any],
    *,
    mode: str,
    model: str,
    fallback: AISummaryBundle,
    valid_evidence_ids: set[str],
) -> AISummaryBundle:
    overview = str(payload.get("overview") or "").strip() or fallback.overview
    raw_highlights = payload.get("highlights")
    highlights: list[dict[str, Any]] = []
    if isinstance(raw_highlights, list):
        for item in raw_highlights[:8]:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "").strip()
            summary = str(item.get("summary") or "").strip()
            if not title and not summary:
                continue
            raw_ids = item.get("evidence_ids")
            ids = [
                str(eid).strip()
                for eid in (raw_ids if isinstance(raw_ids, list) else [])
                if str(eid).strip() in valid_evidence_ids
            ]
            highlights.append(
                {
                    "title": title or "要点",
                    "summary": summary,
                    "evidence_ids": ids,
                    "verified": bool(ids),
                }
            )
    merged_titles = dict(fallback.session_titles)
    raw_titles = payload.get("session_titles")
    if isinstance(raw_titles, dict):
        for key, value in raw_titles.items():
            cleaned = str(value or "").strip()
            if cleaned:
                merged_titles[str(key)] = _trim_title(cleaned, 40)
    return AISummaryBundle(
        mode=mode,
        model=model,
        overview=overview,
        highlights=tuple(highlights) if highlights else fallback.highlights,
        session_titles=merged_titles,
        fallback_reason=None,
    )


def _trim_title(text: str, limit: int) -> str:
    compact = re.sub(r"\s+", " ", text).strip()
    if len(compact) <= limit:
        return compact
    return compact[:limit].rstrip() + "…"
