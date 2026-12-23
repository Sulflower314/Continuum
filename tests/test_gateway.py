"""用合成任务验证两个客户端在同一 SQLite 库上的接续。"""

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from importlib.util import find_spec
from pathlib import Path
from threading import Thread
from unittest.mock import patch

if find_spec("mcp") is None:
    raise unittest.SkipTest('Install ".[gateway]" to exercise the local gateway.')

from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import McpError

from continuum.gateway.http_server import TaskHTTPServer, load_callers
from continuum.gateway.service import Principal, TaskGateway
from continuum.tasks import TaskStore

WRITER = "w" * 32
READER = "r" * 32
OTHER = "o" * 32


class GatewayTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.root / "tasks.db"

    @contextmanager
    def http_server(self):
        callers = {
            WRITER: Principal(actor="http-agent", project_id="demo", can_write=True),
            READER: Principal(actor="observer", project_id="demo"),
            OTHER: Principal(actor="other-agent", project_id="other", can_write=True),
        }
        with TaskHTTPServer(0, TaskGateway(self.db), callers) as server:
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
            thread.start()
            try:
                yield server.server_port
            finally:
                server.shutdown()
                thread.join()

    def http(self, port, operation, values, token=WRITER, *, extra_headers=None):
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        headers.update(extra_headers or {})
        connection = HTTPConnection("127.0.0.1", port, timeout=8)
        try:
            connection.request("POST", f"/v1/tasks/{operation}", json.dumps(values), headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    @contextmanager
    def http_task(self):
        with self.http_server() as port:
            status, reply = self.http(port, "create_task", {"request_id": "demo-1", "goal": "交接"})
            self.assertEqual(status, 200)
            yield port, {"task_id": reply["result"]["task_id"]}

    @contextmanager
    def callers_file(self, entries, env):
        path = self.root / "callers.json"
        path.write_text(json.dumps(entries), encoding="utf-8")
        with patch.dict(os.environ, env):
            yield path

    def mcp_parameters(self, *, write=True, read_all_projects=False):
        args = [
            "-m", "continuum.cli", "gateway", "--db", str(self.db), "mcp",
            "--project-id", "demo", "--actor", "mcp-agent",
        ]
        if write:
            args.append("--allow-write")
        if read_all_projects:
            args.append("--read-all-projects")
        return StdioServerParameters(
            command=sys.executable,
            args=args,
            env={"PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"), "PYTHONUTF8": "1"},
        )

    def test_mcp_to_http_handoff_survives_restart(self):
        async def first_client():
            async with stdio_client(self.mcp_parameters()) as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    await session.initialize()
                    listed = await session.list_tools()
                    self.assertEqual(len(listed.tools), 6)

                    async def call(name, values):
                        reply = await session.call_tool(name, values)
                        self.assertFalse(reply.isError, reply.content)
                        return reply.structuredContent["result"]

                    created = await call("create_task", {"request_id": "demo-1", "goal": "核对合成记录"})
                    task = {"task_id": created["task_id"]}
                    self.assertEqual(created["revision"], 1)
                    await call("update_task", {
                        **task, "expected_revision": 1, "reason": "保留原始记录",
                        "evidence_refs": ["synthetic-evidence"],
                    })
                    blocked = await call("transition_task", {
                        **task, "expected_revision": 2, "to_status": "blocked",
                        "reason": "等待校验", "next_action": "运行校验",
                    })
                    self.assertEqual(blocked["revision"], 3)
                    conflict = await session.call_tool("update_task", {
                        **task, "expected_revision": 2, "next_action": "过期更新",
                    })
                    self.assertTrue(conflict.isError)
                    self.assertEqual(conflict.structuredContent["error"]["actual_revision"], 3)
                    return task

        task = asyncio.run(first_client())
        with self.http_server() as port:
            status, reply = self.http(port, "handoff_task", task)
            handoff = reply["result"]
            self.assertEqual(status, 200)
            self.assertEqual(handoff["task"]["status"], "blocked")
            self.assertEqual(handoff["task"]["blocker"], "等待校验")
            self.assertEqual(handoff["task"]["next_action"], "运行校验")
            self.assertEqual(handoff["decisions"][0]["reason"], "保留原始记录")
            self.assertEqual(handoff["decisions"][0]["actor"], "mcp-agent")
            self.assertEqual(handoff["decisions"][0]["evidence_refs"], ["synthetic-evidence"])

        with self.http_server() as port:
            for revision, status, extra in (
                (3, "in_progress", {}),
                (4, "completed", {"verification": "synthetic tests passed"}),
            ):
                code, reply = self.http(port, "transition_task", {
                    **task, "expected_revision": revision, "to_status": status, **extra,
                })
                self.assertEqual(code, 200, reply)
                self.assertEqual(reply["result"]["revision"], revision + 1)
            _, handoff = self.http(port, "handoff_task", task)
            event = handoff["result"]["events"][-1]
            self.assertEqual(event["actor"], "http-agent")
            self.assertEqual(event["verification"], "synthetic tests passed")
            self.assertEqual(event["after"]["status"], "completed")

    def test_authentication_and_project_scope(self):
        with self.http_task() as (port, task):
            update = {**task, "expected_revision": 1, "next_action": "复查"}
            for token in (None, "z" * 32):
                self.assertEqual(self.http(port, "get_task", task, token)[0], 401)
            self.assertEqual(self.http(port, "get_task", task, READER)[0], 200)
            self.assertEqual(self.http(port, "handoff_task", task, READER)[0], 200)
            self.assertEqual(self.http(port, "update_task", update, READER)[0], 403)
            self.assertEqual(self.http(port, "get_task", task, OTHER)[0], 404)
            self.assertEqual(self.http(port, "handoff_task", task, OTHER)[0], 404)
            self.assertEqual(self.http(port, "update_task", update, OTHER)[0], 404)
            self.assertEqual(self.http(port, "list_tasks", {}, OTHER)[1]["result"], [])
            self.assertEqual(self.http(port, "update_task", {**update, "actor": "spoof"})[0], 400)
            self.assertEqual(self.http(port, "list_tasks", {"project_id": "other"})[0], 400)
            self.assertEqual(self.http(port, "get_task", task)[1]["result"]["revision"], 1)

    def test_revision_conflict_reports_latest_revision(self):
        with self.http_task() as (port, task), ThreadPoolExecutor(max_workers=2) as pool:
            def update(action):
                return self.http(port, "update_task", {
                    **task, "expected_revision": 1, "next_action": action,
                })

            replies = dict(pool.map(update, ("第一条", "第二条")))
            self.assertEqual(set(replies), {200, 409})
            self.assertEqual(replies[409]["error"]["code"], "revision_conflict")
            self.assertEqual(replies[409]["error"]["actual_revision"], 2)
            self.assertEqual(replies[200]["result"]["revision"], 2)

    def test_http_refuses_nonlocal_host_and_browser_origin(self):
        with self.http_task() as (port, _):
            for header in ({"Host": "demo.invalid"}, {"Origin": "http://demo.invalid"}):
                self.assertEqual(self.http(port, "list_tasks", {}, extra_headers=header)[0], 403)

    def test_stdio_read_only_hides_and_rejects_write_tools(self):
        async def read_only():
            async with stdio_client(self.mcp_parameters(write=False)) as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    await session.initialize()
                    tools = (await session.list_tools()).tools
                    self.assertEqual({tool.name for tool in tools}, {"get_task", "list_tasks", "handoff_task"})
                    denied = await session.call_tool("create_task", {"request_id": "t", "goal": "禁止创建"})
                    self.assertTrue(denied.isError)
                    self.assertEqual(denied.structuredContent["error"]["code"], "forbidden")

        asyncio.run(read_only())
        self.assertFalse(self.db.exists())

    def test_stdio_can_read_all_projects_and_write_only_the_primary_project(self):
        with TaskStore(self.db) as store:
            store.create_task("primary-task", "demo", "主项目", actor="user")
            store.create_task("shared-task", "shared", "额外可读项目", actor="user")

        async def check():
            params = self.mcp_parameters(read_all_projects=True)
            async with stdio_client(params) as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    await session.initialize()
                    handoff = await session.call_tool("handoff_task", {"task_id": "shared-task"})
                    self.assertFalse(handoff.isError)
                    self.assertEqual(handoff.structuredContent["result"]["task"]["project_id"], "shared")

                    listed = await session.call_tool("list_tasks", {})
                    self.assertFalse(listed.isError)
                    self.assertEqual(
                        {item["task_id"] for item in listed.structuredContent["result"]},
                        {"primary-task", "shared-task"},
                    )
                    limited = await session.call_tool("list_tasks", {"limit": 1})
                    self.assertEqual(len(limited.structuredContent["result"]), 1)

                    update = {"expected_revision": 1, "next_action": "复查"}
                    denied = await session.call_tool("update_task", {"task_id": "shared-task", **update})
                    self.assertTrue(denied.isError)
                    self.assertEqual(denied.structuredContent["error"]["code"], "task_not_found")
                    changed = await session.call_tool("update_task", {"task_id": "primary-task", **update})
                    self.assertFalse(changed.isError)
                    self.assertEqual(changed.structuredContent["result"]["revision"], 2)

        asyncio.run(check())

    def test_creation_keys_are_project_local_and_stable_across_restart(self):
        request = {"request_id": "demo-1", "goal": "交接"}
        with self.http_task() as (port, first):
            status, second = self.http(port, "create_task", request, OTHER)
            self.assertEqual(status, 200)
            other_id = second["result"]["task_id"]
            self.assertNotEqual(first["task_id"], other_id)
            status, reply = self.http(port, "update_task", {
                **first, "expected_revision": 1, "next_action": "复查",
            })
            self.assertEqual(status, 200)
            self.assertEqual(reply["result"]["revision"], 2)
        with self.http_server() as port:
            status, retry = self.http(port, "create_task", request)
            self.assertEqual(status, 200)
            self.assertEqual(retry["result"]["task_id"], first["task_id"])
            self.assertEqual(retry["result"]["revision"], 2)
            status, retry = self.http(port, "create_task", request, OTHER)
            self.assertEqual(status, 200)
            self.assertEqual(retry["result"]["task_id"], other_id)
            self.assertEqual(retry["result"]["revision"], 1)
            status, _ = self.http(port, "create_task", {**request, "goal": "不同目标"})
            self.assertEqual(status, 409)
        with TaskStore(self.db) as store:
            self.assertEqual(store.get_task(first["task_id"]).project_id, "demo")
            self.assertEqual(store.get_task(other_id).project_id, "other")
            self.assertEqual(len(store.list_events(first["task_id"])), 2)

    def test_gateway_reads_committed_snapshot_while_a_writer_is_active(self):
        with self.http_task() as (port, task), closing(sqlite3.connect(self.db)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE tasks SET next_action = ? WHERE task_id = ?", ("待提交", task["task_id"]))
            status, reply = self.http(port, "handoff_task", task, READER)
            self.assertEqual(status, 200)
            self.assertIsNone(reply["result"]["task"]["next_action"])
            writer.commit()
            status, reply = self.http(port, "get_task", task, READER)
            self.assertEqual(status, 200)
            self.assertEqual(reply["result"]["next_action"], "待提交")

    def test_handoff_bounds_decisions_and_pages_older_notes(self):
        with self.http_task() as (port, task):
            with TaskStore(self.db) as store:
                for i in range(25):
                    store.update_task(**task, actor="http-agent", expected_revision=i + 1, reason=f"决策 {i + 1}")
                store.update_task(**task, actor="http-agent", expected_revision=26, next_action="执行")
            status, reply = self.http(port, "handoff_task", {**task, "recent_limit": 1})
            self.assertEqual(status, 200)
            handoff = reply["result"]
            self.assertEqual([event["revision"] for event in handoff["events"]], [27])
            self.assertEqual([event["revision"] for event in handoff["decisions"]], list(range(7, 27)))
            cursor = handoff["next_decisions_before_revision"]
            self.assertEqual(cursor, 7)
            for revisions, expected_cursor in (([5, 6], 5), ([3, 4], 3), ([2], None)):
                status, reply = self.http(port, "handoff_task", {
                    **task, "recent_limit": 1, "decision_limit": 2, "decisions_before_revision": cursor,
                })
                self.assertEqual(status, 200)
                handoff = reply["result"]
                self.assertEqual([event["revision"] for event in handoff["decisions"]], revisions)
                cursor = handoff["next_decisions_before_revision"]
                self.assertEqual(cursor, expected_cursor)

    def test_unknown_stdio_tool_uses_a_protocol_error(self):
        async def check():
            async with stdio_client(self.mcp_parameters()) as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    await session.initialize()
                    with self.assertRaises(McpError) as error:
                        await session.call_tool("unknown_task_tool", {})
                    self.assertEqual(error.exception.error.code, types.INVALID_PARAMS)

        asyncio.run(check())

    def test_caller_configuration_requires_distinct_environment_tokens(self):
        entry = {"project_id": "demo", "actor": "agent", "token_env": "CTM_DEMO_TOKEN"}
        with self.callers_file([entry, {**entry, "actor": "agent-2"}], {"CTM_DEMO_TOKEN": WRITER}) as path:
            with self.assertRaises(ValueError):
                load_callers(path)
        with self.callers_file([entry], {"CTM_DEMO_TOKEN": READER}) as path:
            self.assertEqual(load_callers(path)[READER].actor, "agent")
            self.assertFalse(load_callers(path)[READER].can_write)


if __name__ == "__main__":
    unittest.main()
