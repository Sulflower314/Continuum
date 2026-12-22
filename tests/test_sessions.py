import json
import tempfile
import unittest
from pathlib import Path

from continuum.evidence import EvidenceStore, import_jsonl
from continuum.sessions import iter_claude_code_project, iter_codex_rollout


def write_lines(path: Path, lines: list[object]) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for line in lines:
            if isinstance(line, str):
                handle.write(line + "\n")
            else:
                handle.write(json.dumps(line, ensure_ascii=False) + "\n")


class CodexRolloutTests(unittest.TestCase):
    def make_rollout(self, directory: Path) -> Path:
        path = directory / "rollout-2026-01-02-demo.jsonl"
        lines: list[object] = [
            "",
            {"type": "session_meta", "timestamp": "2026-01-02T10:00:00Z", "payload": {
                "id": "session-demo-1",
                "timestamp": "2026-01-02T10:00:00Z",
                "cwd": "/synthetic/workspace",
                "originator": "codex_cli_rs",
            }},
            {"type": "response_item", "timestamp": "2026-01-02T10:00:01Z", "payload": {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": "内部指令应跳过"}],
            }},
            {"type": "response_item", "timestamp": "2026-01-02T10:00:02Z", "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "第一条合成用户消息"}],
            }},
            {"type": "event_msg", "timestamp": "2026-01-02T10:00:02Z", "payload": {
                "type": "user_message",
                "message": "第一条合成用户消息",
            }},
            {"type": "response_item", "timestamp": "2026-01-02T10:00:03Z", "payload": {
                "type": "function_call",
                "name": "shell",
                "arguments": "{\"cmd\": \"echo synthetic\"}",
            }},
            {"type": "response_item", "timestamp": "2026-01-02T10:00:04Z", "payload": {
                "type": "reasoning",
                "summary": [{"type": "summary_text", "text": "内部推理"}],
            }},
            {"type": "response_item", "timestamp": "2026-01-02T10:00:05Z", "payload": {
                "type": "message",
                "role": "assistant",
                "content": [
                    {"type": "output_text", "text": "合成助手回复"},
                    {"type": "output_text", "text": "第二段可见文本"},
                ],
            }},
            {"type": "response_item", "timestamp": "2026-01-02T10:00:06Z", "payload": {
                "type": "function_call_output",
                "call_id": "call-1",
                "output": "工具输出应跳过",
            }},
            {"type": "message", "timestamp": "2026-01-02T10:00:08Z", "message_id": "codex-m3",
             "role": "user", "content": "顶层 message 记录"},
            "{坏 JSON",
            "not a json object",
        ]
        write_lines(path, lines)
        return path

    def test_normalizes_messages_and_skips_non_conversation_records(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = self.make_rollout(Path(temp))
            records = list(iter_codex_rollout(path, account="demo-account"))
            self.assertEqual(len(records), 3)
            self.assertEqual([item["role"] for item in records], ["user", "assistant", "user"])
            self.assertEqual(records[0]["source"], "codex")
            self.assertEqual(records[0]["account"], "demo-account")
            self.assertEqual(records[0]["workspace"], "/synthetic/workspace")
            self.assertEqual(records[0]["session_id"], "session-demo-1")
            self.assertEqual(records[0]["content"], "第一条合成用户消息")
            self.assertEqual(records[0]["event_time"], "2026-01-02T10:00:02Z")
            self.assertTrue(records[0]["message_id"])
            self.assertEqual(records[1]["content"], "合成助手回复\n第二段可见文本")
            self.assertEqual(records[1]["event_time"], "2026-01-02T10:00:05Z")
            self.assertEqual(records[2]["message_id"], "codex-m3")
            self.assertEqual(records[2]["content"], "顶层 message 记录")

    def test_generated_message_ids_are_stable_across_parses(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = self.make_rollout(Path(temp))
            first = [item["message_id"] for item in iter_codex_rollout(path)]
            second = [item["message_id"] for item in iter_codex_rollout(path)]
            self.assertEqual(first, second)
            self.assertEqual(len(set(first)), len(first))

    def test_reads_legacy_event_messages_and_completed_items(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "legacy-rollout.jsonl"
            write_lines(path, [
                {"type": "session_meta", "payload": {"id": "legacy", "cwd": "/synthetic/legacy"}},
                {"type": "event_msg", "timestamp": "2026-01-02T13:00:00Z", "payload": {
                    "type": "user_message", "message": "旧格式用户消息",
                }},
                {"type": "event_msg", "timestamp": "2026-01-02T13:00:01Z", "payload": {
                    "type": "item_completed", "item": {
                        "type": "AgentMessage", "content": [{"type": "Text", "text": "新格式助手消息"}],
                    },
                }},
            ])
            records = list(iter_codex_rollout(path))
            self.assertEqual([item["role"] for item in records], ["user", "assistant"])
            self.assertEqual([item["content"] for item in records], ["旧格式用户消息", "新格式助手消息"])

    def test_preserves_parent_and_branch_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "branched-rollout.jsonl"
            write_lines(path, [
                {"type": "session_meta", "payload": {"id": "branched", "cwd": "/synthetic/branch"}},
                {"type": "response_item", "timestamp": "2026-01-02T13:10:00Z", "payload": {
                    "type": "message", "role": "user", "id": "root", "content": "根消息",
                    "branch_id": "branch-a",
                }},
                {"type": "response_item", "timestamp": "2026-01-02T13:10:01Z", "payload": {
                    "type": "message", "role": "assistant", "id": "reply", "content": "分支回复",
                    "parent_id": "root", "branch_id": "branch-a",
                }},
            ])
            records = list(iter_codex_rollout(path))
            self.assertEqual(records[1]["parent_message_id"], "root")
            self.assertEqual(records[1]["branch_id"], "branch-a")

    def test_records_can_be_imported_through_evidence_layer(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source_path = self.make_rollout(root)
            normalized = root / "normalized.jsonl"
            write_lines(normalized, list(iter_codex_rollout(source_path, account="demo")))
            report = import_jsonl(normalized, root / "archive", root / "evidence.db")
            self.assertEqual(report.failed_count, 0)
            self.assertEqual(report.messages_imported, 3)
            self.assertEqual(report.sessions_seen, 1)
            self.assertEqual(report.unknown_time_count, 0)
            with EvidenceStore(root / "evidence.db", root / "archive") as store:
                result = store.search("合成助手回复", source="codex")
                self.assertEqual(len(result), 1)
                self.assertEqual(result[0].role, "assistant")

    def test_keeps_repeated_visible_messages_with_different_times(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "repeated-rollout.jsonl"
            write_lines(path, [
                {"type": "session_meta", "payload": {"id": "repeat", "cwd": "/synthetic/repeat"}},
                {"type": "response_item", "timestamp": "2026-01-02T14:00:00Z", "payload": {
                    "type": "message", "role": "user", "content": "继续",
                }},
                {"type": "response_item", "timestamp": "2026-01-02T14:01:00Z", "payload": {
                    "type": "message", "role": "user", "content": "继续",
                }},
            ])
            records = list(iter_codex_rollout(path))
            self.assertEqual(len(records), 2)
            self.assertNotEqual(records[0]["message_id"], records[1]["message_id"])


class ClaudeCodeProjectTests(unittest.TestCase):
    def make_project_file(self, directory: Path) -> Path:
        path = directory / "claude-session-demo.jsonl"
        lines: list[object] = [
            "",
            {"type": "summary", "summary": "合成摘要记录", "leafUuid": "leaf-1"},
            {"type": "system", "subtype": "init", "sessionId": "claude-session-1",
             "cwd": "/synthetic/claude-workspace", "timestamp": "2026-01-02T11:00:00Z"},
            {"type": "user", "uuid": "msg-user-1", "parentUuid": None,
             "sessionId": "claude-session-1", "cwd": "/synthetic/claude-workspace",
             "timestamp": "2026-01-02T11:00:01.123Z",
             "message": {"role": "user", "content": "合成用户字符串消息"}},
            {"type": "assistant", "uuid": "msg-assistant-1", "parentUuid": "msg-user-1",
             "sessionId": "claude-session-1", "cwd": "/synthetic/claude-workspace",
             "timestamp": "2026-01-02T11:00:02.456Z",
             "message": {"id": "provider-message-1", "role": "assistant", "content": [
                 {"type": "thinking", "thinking": "内部思考应跳过"},
                 {"type": "text", "text": "合成助手文本块"},
                 {"type": "tool_use", "id": "tool-1", "name": "Read", "input": {"path": "demo"}},
                 {"type": "text", "text": "第二个文本块"},
             ]}},
            {"type": "user", "uuid": "msg-tool-result", "parentUuid": "msg-assistant-1",
             "sessionId": "claude-session-1", "cwd": "/synthetic/claude-workspace",
             "timestamp": "2026-01-02T11:00:03.000Z",
             "message": {"role": "user", "content": [
                 {"type": "tool_result", "tool_use_id": "tool-1", "content": "工具输出"},
             ]}},
            {"type": "user", "uuid": "msg-user-blocks", "parentUuid": "msg-tool-result",
             "sessionId": "claude-session-1", "cwd": "/synthetic/claude-workspace",
             "timestamp": "2026-01-02T11:00:04Z",
             "message": {"role": "user", "content": [
                 {"type": "text", "text": "用户文本块"},
                 {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA=="}},
             ]}},
            {"type": "user", "uuid": "msg-meta", "isMeta": True,
             "sessionId": "claude-session-1", "cwd": "/synthetic/claude-workspace",
             "timestamp": "2026-01-02T11:00:05Z",
             "message": {"role": "user", "content": "系统注入的元信息"}},
            {"type": "progress", "sessionId": "claude-session-1",
             "timestamp": "2026-01-02T11:00:06Z", "data": {}},
            "{坏 JSON",
            "[1, 2, 3]",
        ]
        write_lines(path, lines)
        return path

    def test_normalizes_strings_and_content_blocks_and_skips_tools(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = self.make_project_file(Path(temp))
            records = list(iter_claude_code_project(path, account="claude-demo"))
            self.assertEqual(len(records), 3)
            self.assertEqual([item["role"] for item in records], ["user", "assistant", "user"])
            first, second, third = records
            self.assertEqual(first["source"], "claude-code")
            self.assertEqual(first["account"], "claude-demo")
            self.assertEqual(first["workspace"], "/synthetic/claude-workspace")
            self.assertEqual(first["session_id"], "claude-session-1")
            self.assertEqual(first["message_id"], "msg-user-1")
            self.assertEqual(first["content"], "合成用户字符串消息")
            self.assertEqual(first["event_time"], "2026-01-02T11:00:01.123Z")
            self.assertEqual(second["message_id"], "msg-assistant-1")
            self.assertEqual(second["parent_message_id"], "msg-user-1")
            self.assertEqual(second["content"], "合成助手文本块\n第二个文本块")
            self.assertEqual(second["event_time"], "2026-01-02T11:00:02.456Z")
            self.assertEqual(third["message_id"], "msg-user-blocks")
            self.assertEqual(third["content"], "用户文本块")

    def test_missing_uuid_uses_stable_generated_message_id(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "session-without-uuid.jsonl"
            write_lines(path, [
                {"type": "user", "sessionId": "s-no-uuid", "cwd": "/synthetic/no-uuid",
                 "timestamp": "2026-01-02T12:00:00Z",
                 "message": {"role": "user", "content": "没有 uuid 的消息"}},
            ])
            first = list(iter_claude_code_project(path))
            second = list(iter_claude_code_project(path))
            self.assertEqual(len(first), 1)
            self.assertTrue(first[0]["message_id"])
            self.assertEqual(first[0]["message_id"], second[0]["message_id"])
            self.assertEqual(first[0]["session_id"], "s-no-uuid")
            self.assertEqual(first[0]["workspace"], "/synthetic/no-uuid")

    def test_records_can_be_imported_through_evidence_layer(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source_path = self.make_project_file(root)
            normalized = root / "normalized.jsonl"
            write_lines(normalized, list(iter_claude_code_project(source_path, account="demo")))
            report = import_jsonl(normalized, root / "archive", root / "evidence.db")
            self.assertEqual(report.failed_count, 0)
            self.assertEqual(report.messages_imported, 3)
            self.assertEqual(report.sessions_seen, 1)
            self.assertEqual(report.unknown_time_count, 0)
            with EvidenceStore(root / "evidence.db", root / "archive") as store:
                result = store.search("用户文本块", source="claude-code")
                self.assertEqual(len(result), 1)
                self.assertEqual(result[0].role, "user")
                row = store.connection.execute(
                    "SELECT parent_message_id FROM messages WHERE message_id = ?",
                    ("msg-assistant-1",),
                ).fetchone()
                self.assertEqual(row[0], "msg-user-1")


if __name__ == "__main__":
    unittest.main()
