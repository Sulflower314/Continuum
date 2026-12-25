"""Continuum 前端视图共用的清洗、去重、本地时区与 v2 Frontmatter 标记工具。"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


V1_MARKER_RE = re.compile(rb"^<!-- continuum:([a-z0-9-]+):v1 sha256=([0-9a-f]{64}) -->$")
V2_MARKER_RE = re.compile(rb"^<!-- continuum:([a-z0-9-]+):v2 sha256=([0-9a-f]{64}) -->$")

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_USER_REQUEST_RE = re.compile(r"<(?:USER_REQUEST|user_query)>\s*(.*?)\s*</(?:USER_REQUEST|user_query)>", re.DOTALL | re.IGNORECASE)
_STRIP_XML_BLOCKS = (
    ("additional_metadata", re.compile(r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", re.DOTALL | re.IGNORECASE)),
    ("user_settings_change", re.compile(r"<USER_SETTINGS_CHANGE>.*?</USER_SETTINGS_CHANGE>", re.DOTALL | re.IGNORECASE)),
    ("system_message", re.compile(r"<SYSTEM_MESSAGE>.*?</SYSTEM_MESSAGE>", re.DOTALL | re.IGNORECASE)),
    ("system_reminder", re.compile(r"<system-reminder\b[^>]*>.*?</system-reminder>", re.DOTALL | re.IGNORECASE)),
    ("environment_context", re.compile(r"<environment_context>.*?</environment_context>", re.DOTALL | re.IGNORECASE)),
)
_QUESTION_REPLY_RE = re.compile(
    r"<send_user_message_question_reply>\s*(.*?)\s*</send_user_message_question_reply>",
    re.DOTALL | re.IGNORECASE,
)
_FILES_MENTIONED_RE = re.compile(
    r"(?im)^#\s*Files mentioned by the user:\s*\n(.*?)(?=\n#\s|\Z)",
    re.DOTALL,
)
_FILE_HEADING_RE = re.compile(r"(?m)^##\s+([^\r\n:]+)")

_FIXED_TZ_ALIASES: dict[str, tuple[int, str]] = {
    "asia/shanghai": (8, "Asia/Shanghai"),
    "asia/beijing": (8, "Asia/Shanghai"),
    "asia/chongqing": (8, "Asia/Shanghai"),
    "asia/hong_kong": (8, "Asia/Hong_Kong"),
    "asia/taipei": (8, "Asia/Taipei"),
    "asia/tokyo": (9, "Asia/Tokyo"),
    "utc": (0, "UTC"),
    "etc/utc": (0, "UTC"),
    "z": (0, "UTC"),
}
_OFFSET_RE = re.compile(r"^([+-])(\d{2}):?(\d{2})$")


def resolve_display_timezone(value: str | None = None) -> tuple[tzinfo, str]:
    """解析用于前端展示和按日分组的时区。

    默认读取 CONTINUUM_DISPLAY_TIMEZONE；未设置时使用本机当前时区。
    在缺少 tzdata 的 Windows 环境中自动回退到固定偏移时区。
    """

    raw = (value if value is not None else os.environ.get("CONTINUUM_DISPLAY_TIMEZONE") or "").strip()
    if not raw or raw.casefold() == "local":
        local_tz = datetime.now().astimezone().tzinfo or timezone.utc
        offset = datetime.now(local_tz).utcoffset() or timedelta(0)
        if offset == timedelta(hours=8):
            return local_tz, "Asia/Shanghai"
        return local_tz, _format_offset_label(offset)

    lowered = raw.casefold()
    match = _OFFSET_RE.fullmatch(raw)
    if match:
        sign = 1 if match.group(1) == "+" else -1
        hours = int(match.group(2))
        minutes = int(match.group(3))
        if hours > 23 or minutes > 59:
            raise ValueError(f"无效时区偏移: {raw}")
        offset = timedelta(hours=hours, minutes=minutes) * sign
        return timezone(offset), f"{match.group(1)}{hours:02d}:{minutes:02d}"

    try:
        zone = ZoneInfo(raw)
        return zone, raw
    except (ZoneInfoNotFoundError, ValueError):
        if lowered in _FIXED_TZ_ALIASES:
            hours, label = _FIXED_TZ_ALIASES[lowered]
            return timezone(timedelta(hours=hours)), label
        raise ValueError(f"无法识别的时区: {raw}（支持如 Asia/Shanghai、+08:00、UTC、local）")


def _format_offset_label(offset: timedelta) -> str:
    total_minutes = int(offset.total_seconds() // 60)
    sign = "+" if total_minutes >= 0 else "-"
    total_minutes = abs(total_minutes)
    return f"{sign}{total_minutes // 60:02d}:{total_minutes % 60:02d}"


def parse_iso_datetime(value: str | None) -> datetime | None:
    """将 ISO 8601 时间字符串解析为带时区的 datetime。"""

    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if len(text) == 10 and text[4:5] == "-" and text[7:8] == "-":
        text += "T00:00:00+00:00"
    elif text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def format_local_iso(value: str | None, tz: tzinfo) -> str | None:
    parsed = parse_iso_datetime(value)
    if parsed is None:
        return None
    return parsed.astimezone(tz).isoformat(timespec="seconds")


def format_local_date(value: str | None, raw: str | None, tz: tzinfo, *, precision: str | None = None) -> str:
    """返回用于按日分组的本地日期 YYYY-MM-DD；日期级精度保留原始日期。"""

    if precision == "day" and raw and len(raw) >= 10 and raw[4:5] == "-" and raw[7:8] == "-":
        return raw[:10]
    parsed = parse_iso_datetime(value or raw)
    if parsed is not None:
        return parsed.astimezone(tz).strftime("%Y-%m-%d")
    candidate = raw or value or ""
    if len(candidate) >= 10 and candidate[4:5] == "-" and candidate[7:8] == "-":
        return candidate[:10]
    return "未知时间"


def format_local_clock(value: str | None, raw: str | None, tz: tzinfo, *, precision: str | None = None) -> str:
    """返回面向阅读的本地时间字符串（如 14:27 或 2026-12-02 22:27）。"""

    if precision == "day":
        return (raw or value or "未知")[:10]
    parsed = parse_iso_datetime(value or raw)
    if parsed is None:
        return raw or value or "未知"
    return parsed.astimezone(tz).strftime("%Y-%m-%d %H:%M")


def format_local_hhmm(value: str | None, raw: str | None, tz: tzinfo, *, precision: str | None = None) -> str:
    if precision == "day":
        return "全天"
    parsed = parse_iso_datetime(value or raw)
    if parsed is None:
        return "--:--"
    return parsed.astimezone(tz).strftime("%H:%M")


def clean_message_text(content: str) -> tuple[str, list[str]]:
    """剥离客户端协议包裹与机器噪声，保留真实用户意图与回复正文。

    本函数仅用于视图层展示与摘要提取，绝不改写原始证据库正文。
    """

    text = _CONTROL_CHAR_RE.sub("", content).replace("\r\n", "\n").replace("\r", "\n")
    tags: list[str] = []

    # 1. 处理 <USER_REQUEST>...</USER_REQUEST>：剥离外壳标签，保留用户真实请求正文。
    user_requests = [m.strip() for m in _USER_REQUEST_RE.findall(text) if m.strip()]
    if user_requests:
        tags.append("user_request_unwrap")
        text = "\n".join(user_requests)

    # 2. 剔除纯系统元数据块。
    for tag_name, pattern in _STRIP_XML_BLOCKS:
        if pattern.search(text):
            tags.append(tag_name)
            text = pattern.sub("", text)

    # 3. 解析 Codex 问答选择回复，保留用户的真实选项内容。
    if _QUESTION_REPLY_RE.search(text):
        tags.append("question_reply_extract")
        text = _QUESTION_REPLY_RE.sub(_replace_question_reply, text)

    # 4. 折叠自动注入的附件清单头，避免淹没摘要前部。
    if _FILES_MENTIONED_RE.search(text):
        tags.append("files_header_fold")
        text = _FILES_MENTIONED_RE.sub(_replace_files_header, text)

    cleaned = re.sub(r"\n{3,}", "\n\n", text).strip()
    return cleaned, tags


def _replace_question_reply(match: re.Match[str]) -> str:
    raw = match.group(1).strip()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return raw
    items = parsed if isinstance(parsed, list) else [parsed]
    answers: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        answer = item.get("answer")
        if isinstance(answer, list):
            answer_text = "、".join(str(x).strip() for x in answer if str(x).strip())
        elif answer is not None:
            answer_text = str(answer).strip()
        else:
            answer_text = ""
        if answer_text:
            answers.append(f"选择了：「{answer_text}」")
    return "；".join(answers) if answers else "（已回复选项）"


def _replace_files_header(match: re.Match[str]) -> str:
    body = match.group(1)
    files = [name.strip() for name in _FILE_HEADING_RE.findall(body) if name.strip()]
    if not files:
        return "[附文件引用]"
    preview = "、".join(files[:3])
    suffix = f" 等 {len(files)} 个文件" if len(files) > 3 else ""
    return f"[附文件：{preview}{suffix}]"


def compact_preview(content: str, max_chars: int | None = 240) -> tuple[str, list[str], bool]:
    """清洗并生成适合 Obsidian 展示的单行安全摘要。

    返回 (安全文本, 触发的清洗标签, 是否发生截断)。
    """

    cleaned, tags = clean_message_text(content)
    compact = re.sub(r"\s+", " ", cleaned).strip()
    if not compact:
        return "（空内容）", tags, False
    total = len(compact)
    if max_chars is not None and max_chars > 0 and total > max_chars:
        snippet = compact[:max_chars].rstrip()
        return f"{escape_markdown_text(snippet)}…（共 {total} 字）", tags, True
    return escape_markdown_text(compact), tags, False


def escape_markdown_text(value: str) -> str:
    """转义会破坏表格或触发原始 HTML 解析的字符。"""

    cleaned = _CONTROL_CHAR_RE.sub("", value)
    return (
        cleaned.replace("\\", "\\\\")
        .replace("\n", " ")
        .replace("\r", " ")
        .replace("|", "\\|")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def render_yaml_frontmatter(fields: Mapping[str, Any]) -> str:
    """渲染稳定、确定性的 YAML Frontmatter（仅依赖标准库）。"""

    lines = ["---"]
    for key, value in fields.items():
        if value is None:
            continue
        if isinstance(value, bool):
            lines.append(f"{key}: {'true' if value else 'false'}")
        elif isinstance(value, (int, float)):
            lines.append(f"{key}: {value}")
        elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            items = list(value)
            if not items:
                lines.append(f"{key}: []")
            else:
                lines.append(f"{key}:")
                for item in items:
                    lines.append(f"  - {_yaml_scalar(item)}")
        else:
            lines.append(f"{key}: {_yaml_scalar(value)}")
    lines.append("---")
    return "\n".join(lines)


def _yaml_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = _CONTROL_CHAR_RE.sub("", str(value)).replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    if text == "":
        return '""'
    if re.fullmatch(r"[A-Za-z0-9_./+:-]+", text) and text.lower() not in {"true", "false", "null", "yes", "no", "on", "off"}:
        if not text[0] in "-?:@#&*!|>'" and ":" not in text or re.fullmatch(r"\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}:\d{2}([+-]\d{2}:\d{2}|Z))?", text):
            return text
    return json.dumps(text, ensure_ascii=False)


def wrap_v2_markdown(kind: str, frontmatter: Mapping[str, Any], body: str) -> str:
    """生成纯 Frontmatter（v3）受保护 Markdown 文件。

    YAML Frontmatter 位于文件第 1 行，并将 SHA-256 校验值写入 Frontmatter 末尾的
    `continuum_sha256` 字段，正文不再插入任何 `<!-- ... -->` HTML 注释，彻底避免
    Obsidian 悬浮预览（Page Preview）把隐藏注释渲染为可见代码块。
    """

    ordered_fields: dict[str, Any] = {}
    for key, value in frontmatter.items():
        if key == "continuum_sha256":
            continue
        ordered_fields[key] = value
    ordered_fields["continuum_kind"] = kind
    ordered_fields["continuum_schema"] = 3
    ordered_fields["continuum_generated"] = True

    yaml_without_sha = render_yaml_frontmatter(ordered_fields).replace("\r\n", "\n").replace("\r", "\n")
    normalized_body = body.replace("\r\n", "\n").replace("\r", "\n").lstrip("\n")
    if not normalized_body.endswith("\n"):
        normalized_body += "\n"
    payload = f"{yaml_without_sha}\n{normalized_body}"
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()

    ordered_fields["continuum_sha256"] = digest
    yaml_with_sha = render_yaml_frontmatter(ordered_fields).replace("\r\n", "\n").replace("\r", "\n")
    return f"{yaml_with_sha}\n{normalized_body}"


_V3_KIND_RE = re.compile(rb"^continuum_kind:\s*\"?([a-z0-9-]+)\"?$")
_V3_SHA_RE = re.compile(rb"^continuum_sha256:\s*\"?([0-9a-f]{64})\"?$")


def detect_generated_kind(content: bytes) -> str | None:
    """检测文件是否为未被手工篡改的 Continuum 生成视图（兼容 v1 / v2 / v3）。"""

    # v1: 首行注释标记
    first_line, separator, body = content.partition(b"\n")
    if separator:
        match = V1_MARKER_RE.fullmatch(first_line)
        if match is not None and hashlib.sha256(body).hexdigest().encode("ascii") == match.group(2):
            return match.group(1).decode("ascii")

    # v2 / v3: 顶部 YAML Frontmatter
    if content.startswith(b"---\n"):
        closing = content.find(b"\n---\n", 4)
        if closing != -1:
            yaml_end = closing + len(b"\n---")
            yaml_bytes = content[:yaml_end]
            rest = content[yaml_end + 1 :]  # skip '\n' after '---'

            # v2: Frontmatter 后紧跟 HTML 注释校验行
            marker_line, sep2, body_after = rest.partition(b"\n")
            if sep2:
                match_v2 = V2_MARKER_RE.fullmatch(marker_line)
                if match_v2 is not None:
                    payload = yaml_bytes + b"\n" + body_after
                    if hashlib.sha256(payload).hexdigest().encode("ascii") == match_v2.group(2):
                        return match_v2.group(1).decode("ascii")

            # v3: 纯 Frontmatter，末行字段为 continuum_sha256
            if b"\r" not in yaml_bytes:
                yaml_lines = yaml_bytes.split(b"\n")
                if len(yaml_lines) >= 4 and yaml_lines[0] == b"---" and yaml_lines[-1] == b"---":
                    sha_match = _V3_SHA_RE.fullmatch(yaml_lines[-2])
                    if sha_match is not None:
                        detected_kind: str | None = None
                        for line in yaml_lines[1:-2]:
                            kind_match = _V3_KIND_RE.fullmatch(line)
                            if kind_match is not None:
                                detected_kind = kind_match.group(1).decode("ascii")
                                break
                        if detected_kind is not None:
                            yaml_without_sha = b"\n".join((*yaml_lines[:-2], b"---"))
                            payload = yaml_without_sha + b"\n" + rest
                            if hashlib.sha256(payload).hexdigest().encode("ascii") == sha_match.group(1):
                                return detected_kind
    return None
