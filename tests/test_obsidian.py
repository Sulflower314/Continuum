import hashlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from threading import Event
from unittest.mock import patch

import continuum.obsidian.home as task_home_module
from continuum.cli import main
from continuum.memory import FakeMemoryBackend, MemoryStore
from continuum.memory.queue import ExtractionQueue
from continuum.obsidian import (
    HOME_FILENAME,
    ExportScope,
    InvalidScopeError,
    ManualFileError,
    TaskHomeError,
    UnsafeTaskPathError,
    UnsafeVaultError,
    generate_task_home,
    render_project_snapshot,
    render_task_home,
)
from continuum.obsidian.cli import (
    default_generated_dir,
    default_handwritten_dir,
    default_repository_root,
    default_task_database_path,
    default_vault_dir,
)
from continuum.tasks import Handoff, Task, TaskEvent, TaskStatus, TaskStore


GENERATED_AT = "2026-12-22T08:00:00+00:00"


def make_task(
    task_id: str,
    *,
    project_id: str = "项目甲",
    goal: str = "完成任务",
    status: str = "todo",
    next_action: str | None = None,
    blocker: str | None = None,
    owner: str | None = None,
    revision: int = 1,
    updated_at: str = "2026-12-22T07:00:00+00:00",
) -> Task:
    return Task(
        task_id=task_id,
        project_id=project_id,
        goal=goal,
        status=status,
        next_action=next_action,
        blocker=blocker,
        owner=owner,
        revision=revision,
        created_at=updated_at,
        updated_at=updated_at,
    )


def make_event(
    event_id: str,
    task_id: str,
    *,
    revision: int = 1,
    event_type: str = "updated",
    recorded_at: str = "2026-12-22T07:00:00+00:00",
    actor: str = "codex",
    reason: str | None = None,
    verification: str | None = None,
    evidence_refs: tuple[str, ...] = (),
    user_confirmed: bool | None = False,
) -> TaskEvent:
    return TaskEvent(
        event_id=event_id,
        task_id=task_id,
        revision=revision,
        event_type=event_type,
        before=None,
        after={"task_id": task_id},
        actor=actor,
        recorded_at=recorded_at,
        reason=reason,
        verification=verification,
        evidence_refs=evidence_refs,
        user_confirmed=user_confirmed,
    )


def make_handoff(
    task: Task,
    *,
    events: tuple[TaskEvent, ...] = (),
    decisions: tuple[TaskEvent, ...] | None = None,
    has_more_events: bool = False,
) -> Handoff:
    if decisions is None:
        decisions = tuple(
            event for event in events if event.reason is not None or event.evidence_refs
        )
    return Handoff(
        schema_version=2,
        task=task,
        events=events,
        decisions=decisions,
        has_more_events=has_more_events,
    )


class RenderTaskHomeTests(unittest.TestCase):
    def test_empty_home_contains_overview_and_all_status_groups(self) -> None:
        content = render_task_home([], generated_at=GENERATED_AT)

        self.assertTrue(content.startswith("---\n"))
        self.assertIn("continuum_kind: task-home\n", content)
        self.assertIn("continuum_sha256: ", content)
        self.assertNotIn("<!-- continuum:", content)
        self.assertIn("# Continuum 指挥中心", content)
        self.assertIn(f"UTC：`{GENERATED_AT}`", content)
        self.assertIn("最近更新 无", content)
        self.assertIn("任务总数：0", content)
        self.assertIn("当前没有阻塞或待推进的活跃任务", content)
        labels = {
            TaskStatus.TODO: "待办",
            TaskStatus.IN_PROGRESS: "进行中",
            TaskStatus.BLOCKED: "已阻塞",
            TaskStatus.NEEDS_USER: "等待用户",
            TaskStatus.COMPLETED: "已完成",
            TaskStatus.CANCELLED: "已取消",
        }
        for status in TaskStatus:
            self.assertIn(f"### {labels[status]}（{status.value}，0）", content)
        self.assertTrue(content.endswith("\n"))
        self.assertNotIn("\r", content)

    def test_multiple_statuses_chinese_fields_events_and_decisions(self) -> None:
        blocked_event = make_event(
            "evt-blocked-2",
            "任务-阻塞",
            revision=2,
            event_type="transitioned",
            recorded_at="2026-12-22T06:30:00+00:00",
            actor="审核代理",
            reason="等待外部接口开放",
            verification="接口尚未返回结果",
            evidence_refs=("ev-001", "ev-002"),
            user_confirmed=True,
        )
        created_event = make_event(
            "evt-blocked-1",
            "任务-阻塞",
            revision=1,
            event_type="created",
            recorded_at="2026-12-22T06:00:00+00:00",
            actor="用户",
        )
        handoffs = [
            make_handoff(
                make_task(
                    "任务-待办",
                    goal="整理中文任务首页",
                    owner="小明",
                    next_action="补充边界样例",
                    updated_at="2026-12-22T05:00:00+00:00",
                )
            ),
            make_handoff(
                make_task(
                    "任务-进行",
                    goal="实现生成模块",
                    status="in_progress",
                    revision=3,
                    owner="小红",
                    next_action="运行完整测试",
                    updated_at="2026-12-22T06:00:00+00:00",
                )
            ),
            make_handoff(
                make_task(
                    "任务-阻塞",
                    project_id="项目-乙",
                    goal="接入外部服务",
                    status="blocked",
                    revision=2,
                    owner="小陈",
                    next_action="联系接口负责人",
                    blocker="等待外部接口开放",
                    updated_at="2026-12-22T06:30:00+00:00",
                ),
                events=(created_event, blocked_event),
                decisions=(blocked_event,),
            ),
            make_handoff(
                make_task(
                    "任务-等用户",
                    goal="等待用户确认文案",
                    status="needs_user",
                    next_action="等待用户回复",
                    updated_at="2026-12-22T04:00:00+00:00",
                )
            ),
            make_handoff(
                make_task(
                    "任务-完成",
                    goal="完成基线测试",
                    status="completed",
                    next_action="归档结果",
                    updated_at="2026-12-22T03:00:00+00:00",
                )
            ),
            make_handoff(
                make_task(
                    "任务-取消",
                    goal="停止旧方案",
                    status="cancelled",
                    updated_at="2026-12-22T02:00:00+00:00",
                )
            ),
        ]

        content = render_task_home(handoffs, generated_at=GENERATED_AT)

        self.assertIn("任务总数：6", content)
        self.assertIn("task_count: 6", content)
        for status in TaskStatus:
            self.assertIn(f"（{status.value}，1）", content)
        for expected in (
            "整理中文任务首页",
            "任务-阻塞",
            "项目-乙",
            "#ct/blocked",
            "联系接口负责人",
            "等待外部接口开放",
            "[[任务/项目-乙/任务-阻塞|任务-阻塞]]",
            "[[任务/项目-乙/任务-阻塞#证据引用|任务-阻塞的证据引用]]",
        ):
            self.assertIn(expected, content)
        self.assertIn("> [!focus] 📌 今日焦点", content)
        self.assertIn("等待外部接口开放", content.split("## 项目指挥台", 1)[0])
        self.assertIn("[[项目/项目-乙\\|项目-乙]]", content)
        self.assertNotIn("证据正文", content)
        self.assertNotIn("\r", content)

    def test_sorting_is_deterministic_and_input_order_independent(self) -> None:
        old_event = make_event(
            "event-old",
            "task-a",
            revision=2,
            recorded_at="2026-12-22T05:00:00+00:00",
        )
        new_event = make_event(
            "event-new",
            "task-a",
            revision=3,
            recorded_at="2026-12-22T06:00:00+00:00",
        )
        handoffs = [
            make_handoff(
                make_task("task-b", updated_at="2026-12-22T07:00:00+00:00"),
                events=(old_event, new_event),
            ),
            make_handoff(make_task("task-a", updated_at="2026-12-22T07:00:00+00:00")),
            make_handoff(make_task("task-c", updated_at="2026-12-22T08:00:00+00:00")),
            make_handoff(
                make_task(
                    "task-progress",
                    status="in_progress",
                    updated_at="2026-12-22T09:00:00+00:00",
                )
            ),
        ]

        first = render_task_home(handoffs, generated_at=GENERATED_AT)
        second = render_task_home(list(reversed(handoffs)), generated_at=GENERATED_AT)

        self.assertEqual(first, second)
        todo_section = first.split("### 待办（todo，", 1)[1].split("### 进行中", 1)[0]
        position_c = todo_section.index("task-c")
        position_a = todo_section.index("task-a")
        position_b = todo_section.index("task-b")
        self.assertLess(position_c, position_a)
        self.assertLess(position_a, position_b)

    def test_rejects_unsafe_task_and_project_paths(self) -> None:
        cases = [
            ("task_id", "../逃逸"),
            ("task_id", "..\\逃逸"),
            ("task_id", "/绝对路径"),
            ("task_id", "C:逃逸"),
            ("task_id", ".."),
            ("project_id", "项目/子目录"),
            ("project_id", "../../逃逸"),
        ]
        for field, value in cases:
            with self.subTest(field=field, value=value):
                task = make_task(
                    value if field == "task_id" else "task-1",
                    project_id=value if field == "project_id" else "project-1",
                )
                with self.assertRaises(UnsafeTaskPathError):
                    render_task_home([make_handoff(task)], generated_at=GENERATED_AT)

    def test_special_identifiers_produce_safe_internal_links(self) -> None:
        task = make_task("任务 #1|[]", project_id="项目 A")
        content = render_task_home([make_handoff(task)], generated_at=GENERATED_AT)

        expected_target = "任务/项目%20A/任务%20%231%7C%5B%5D"
        self.assertIn(f"[[{expected_target}|任务%20%231%7C%5B%5D]]", content)
        self.assertNotIn("[[任务/项目 A/任务 #1", content)

    def test_project_snapshot_contains_statistics_links_and_work_state(self) -> None:
        evidence_event = make_event(
            "event-blocked",
            "任务-阻塞",
            revision=2,
            event_type="transitioned",
            evidence_refs=("ev:raw|id#001",),
        )
        handoffs = [
            make_handoff(
                make_task(
                    "任务-推进",
                    goal="推进项目核心工作",
                    status="in_progress",
                    owner="小明",
                    next_action="提交下一版实现",
                    updated_at="2026-12-22T07:00:00+00:00",
                )
            ),
            make_handoff(
                make_task(
                    "任务-阻塞",
                    goal="接入外部依赖",
                    status="blocked",
                    blocker="等待接口权限",
                    next_action="联系负责人",
                    updated_at="2026-12-22T06:00:00+00:00",
                ),
                events=(evidence_event,),
                decisions=(evidence_event,),
            ),
            make_handoff(
                make_task(
                    "任务-待办",
                    goal="补充回归测试",
                    status="todo",
                    next_action="运行完整测试",
                    updated_at="2026-12-22T05:00:00+00:00",
                )
            ),
        ]

        home = render_task_home(handoffs, generated_at=GENERATED_AT)
        project = render_project_snapshot(
            "项目甲", handoffs, generated_at=GENERATED_AT
        )

        self.assertIn("[[项目/项目甲\\|项目甲]]", home)
        self.assertTrue(project.startswith("---\n"))
        self.assertIn("continuum_kind: project-page\n", project)
        self.assertIn("continuum_sha256: ", project)
        self.assertNotIn("<!-- continuum:", project)
        for expected in (
            "# 项目：项目甲",
            "task_count: 3",
            "active_count: 2",
            "blocked_count: 1",
            "| 任务总数 | 3 |",
            "| 活跃中 | 2 |",
            "| 已阻塞 | 1 |",
            "## 全部任务",
            "[[任务/项目甲/任务-推进\\|任务-推进]]",
            "[[任务/项目甲/任务-阻塞\\|任务-阻塞]]",
            "[[任务/项目甲/任务-待办\\|任务-待办]]",
            "提交下一版实现",
            "等待接口权限",
            "联系负责人",
            "运行完整测试",
            "ev:raw|id#001",
            "#证据引用",
            "[[00 首页|返回指挥中心]]",
        ):
            self.assertIn(expected, project)

        with self.assertRaises(TaskHomeError):
            render_project_snapshot("项目乙", handoffs, generated_at=GENERATED_AT)


class GenerateTaskHomeTests(unittest.TestCase):
    def setUp(self) -> None:
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(root)
        self.database = self.root / "tasks.db"
        self.vault = self.root / "vault"

    def create_task(self, task_id: str, **kwargs: object) -> None:
        values = dict(kwargs)
        project_id = str(values.pop("project_id", "项目甲"))
        goal = str(values.pop("goal", "完成任务"))
        actor = str(values.pop("actor", "用户"))
        with TaskStore(self.database) as store:
            store.create_task(task_id, project_id, goal, actor=actor, **values)

    def test_empty_database_generates_home_and_auto_creates_vault(self) -> None:
        with TaskStore(self.database):
            pass
        nested_vault = self.vault / "嵌套目录"

        report = generate_task_home(
            self.database,
            nested_vault,
            generated_at=GENERATED_AT,
        )

        self.assertTrue(report.changed)
        self.assertEqual(report.written_files, 6)
        self.assertEqual(report.task_count, 0)
        self.assertEqual(report.detail_count, 0)
        self.assertEqual(report.project_count, 0)
        self.assertEqual(report.project_snapshot_count, 0)
        self.assertEqual(report.generated_dir, nested_vault.resolve())
        self.assertIsNone(report.handwritten_dir)
        self.assertEqual(report.scope["mode"], "project_allowlist")
        self.assertEqual(report.scope["project_ids"], [])
        self.assertEqual(report.home_path, (nested_vault / HOME_FILENAME).resolve())
        self.assertEqual(
            report.status_counts,
            {status.value: 0 for status in TaskStatus},
        )
        home = replay_bytes(report.home_path).decode("utf-8")
        self.assertIn("# Continuum 指挥中心", home)
        self.assertIn("[[视图/任务.base|任务动态表（Bases）]]", home)
        self.assertIn("[[覆盖报告|来源覆盖报告]]", home)
        self.assertNotIn("\r", home)

    def test_database_handoffs_render_fields_events_decisions_without_evidence_body(self) -> None:
        with TaskStore(self.database) as store:
            store.create_task(
                "任务一",
                "项目甲",
                "接入外部接口",
                actor="用户",
                owner="小陈",
                next_action="准备环境",
            )
            store.transition_task(
                "任务一",
                "blocked",
                expected_revision=1,
                actor="审核代理",
                reason="等待第三方接口",
                next_action="联系接口负责人",
                evidence_refs=["ev-ref-1"],
            )
            store.create_task(
                "任务二",
                "项目甲",
                "完成回归测试",
                actor="用户",
            )
            store.transition_task(
                "任务二",
                "in_progress",
                expected_revision=1,
                actor="测试代理",
            )
            store.transition_task(
                "任务二",
                "completed",
                expected_revision=2,
                actor="测试代理",
                reason="验证完成",
                verification="全部用例通过",
                user_confirmed=True,
                evidence_refs=["ev-ref-2"],
            )
            store.create_task(
                "任务三",
                "项目乙",
                "整理说明文档",
                actor="用户",
                owner="小王",
                next_action="补充使用示例",
            )

        connection = sqlite3.connect(self.database)
        try:
            connection.execute("CREATE TABLE evidence_probe (content TEXT NOT NULL)")
            connection.execute(
                "INSERT INTO evidence_probe (content) VALUES (?)",
                ("绝密证据正文不应出现在视图中",),
            )
            connection.commit()
        finally:
            connection.close()
        expected_handoffs = self.load_handoffs()
        before_hash = hashlib.sha256(self.database.read_bytes()).hexdigest()

        report = generate_task_home(
            self.database,
            self.vault,
            project_ids={"项目甲", "项目乙"},
            generated_at=GENERATED_AT,
        )

        self.assertEqual(report.task_count, 3)
        self.assertEqual(report.detail_count, 3)
        self.assertEqual(report.project_count, 2)
        self.assertEqual(report.project_snapshot_count, 2)
        self.assertEqual(report.scope["project_ids"], ["项目乙", "项目甲"])
        self.assertEqual(report.scope["matched_project_ids"], ["项目乙", "项目甲"])
        self.assertEqual(report.status_counts["blocked"], 1)
        self.assertEqual(report.status_counts["completed"], 1)
        self.assertEqual(report.status_counts["todo"], 1)
        self.assertEqual(report.event_count, 6)
        self.assertEqual(report.decision_count, 2)
        home = (self.vault / HOME_FILENAME).read_text(encoding="utf-8")
        for expected in (
            "任务一",
            "项目甲",
            "接入外部接口",
            "#ct/blocked",
            "联系接口负责人",
            "等待第三方接口",
            "[[任务/项目甲/任务一|任务一]]",
            "[[视图/任务.base|任务动态表（Bases）]]",
        ):
            self.assertIn(expected, home)
        detail_one = (self.vault / "任务" / "项目甲" / "任务一.md").read_text("utf-8")
        for expected in (
            "# 任务一",
            "等待第三方接口",
            'owner: "小陈"',
            "ev-ref-1",
            "[[00 首页|返回指挥中心]]",
        ):
            self.assertIn(expected, detail_one)
        detail_two = (self.vault / "任务" / "项目甲" / "任务二.md").read_text("utf-8")
        for expected in ("全部用例通过", "ev-ref-2", "用户确认：是"):
            self.assertIn(expected, detail_two)
        self.assertTrue((self.vault / "任务" / "项目乙" / "任务三.md").is_file())
        self.assertNotIn("绝密证据正文不应出现在视图中", home)
        for detail in self.vault.rglob("*.md"):
            self.assertNotIn("绝密证据正文不应出现在视图中", detail.read_text("utf-8"))
        self.assertEqual(hashlib.sha256(self.database.read_bytes()).hexdigest(), before_hash)

    def test_coverage_and_memory_views_use_read_only_scoped_data(self) -> None:
        self.create_task("任务-甲", project_id="项目甲", goal="生成数据视图")
        memory_database = self.root / "memory.db"
        with MemoryStore(memory_database) as store:
            for project_id, value in (("项目甲", "Python"), ("项目乙", "Rust")):
                candidate_id = store.enqueue_candidate(
                    content=f"我正在使用 {value}",
                    subject="language",
                    predicate="uses",
                    value=value,
                    kind="preference",
                    scope=f"project:{project_id}",
                    sensitivity="normal",
                    confidence=0.9,
                    valid_from=None,
                    valid_to=None,
                    evidence_ids=[f"evidence-{project_id}"],
                    evidence_versions=[1],
                    source_role="user",
                )
                self.assertIsNotNone(candidate_id)
                self.assertIsNotNone(ExtractionQueue(store, FakeMemoryBackend()).process_one())
        before_hash = hashlib.sha256(memory_database.read_bytes()).hexdigest()

        report = generate_task_home(
            self.database,
            self.vault,
            memory_database=memory_database,
            project_ids={"项目甲"},
            generated_at=GENERATED_AT,
        )

        self.assertTrue(report.memory_ready)
        self.assertEqual(report.coverage_entry_count, 11)
        self.assertEqual(report.memory_card_count, 1)
        self.assertEqual(report.review_count, 1)
        self.assertTrue((self.vault / "覆盖报告.md").is_file())
        self.assertTrue((self.vault / "记忆审核队列.md").is_file())
        memory_pages = list((self.vault / "记忆").glob("*.md"))
        self.assertEqual(len(memory_pages), 1)
        home = (self.vault / HOME_FILENAME).read_text(encoding="utf-8")
        card = memory_pages[0].read_text(encoding="utf-8")
        queue = (self.vault / "记忆审核队列.md").read_text(encoding="utf-8")
        self.assertIn("[[覆盖报告|来源覆盖报告]]", home)
        self.assertIn("[[记忆审核队列|记忆审核队列]]", home)
        self.assertIn("我正在使用 Python", card)
        self.assertIn("evidence-项目甲", card)
        self.assertIn("ctm memory review", queue)
        self.assertNotIn("Rust", "\n".join(path.read_text(encoding="utf-8") for path in self.vault.rglob("*.md")))
        self.assertEqual(hashlib.sha256(memory_database.read_bytes()).hexdigest(), before_hash)

    def test_repeated_generation_is_byte_identical_and_can_rebuild(self) -> None:
        self.create_task("task-1", goal="重复生成测试", next_action="继续保持确定性")

        first = generate_task_home(
            self.database,
            self.vault,
            project_ids={"项目甲"},
            generated_at=GENERATED_AT,
        )
        first_home = replay_bytes(first.home_path)
        first_detail = replay_bytes(self.vault / "任务" / "项目甲" / "task-1.md")
        second = generate_task_home(
            self.database,
            self.vault,
            project_ids={"项目甲"},
            generated_at=GENERATED_AT,
        )

        self.assertTrue(first.changed)
        self.assertEqual(first.written_files, 8)
        self.assertFalse(second.changed)
        self.assertEqual(second.written_files, 0)
        self.assertEqual(replay_bytes(second.home_path), first_home)
        self.assertEqual(
            replay_bytes(self.vault / "任务" / "项目甲" / "task-1.md"),
            first_detail,
        )

        rebuilt = generate_task_home(
            self.database,
            self.vault,
            project_ids={"项目甲"},
            generated_at="2026-12-22T09:00:00+00:00",
        )
        self.assertTrue(rebuilt.changed)
        self.assertEqual(rebuilt.written_files, 3)
        self.assertIn(
            "2026-12-22T09:00:00+00:00",
            rebuilt.home_path.read_text(encoding="utf-8"),
        )

    def test_refuses_to_overwrite_manual_or_modified_files(self) -> None:
        self.create_task("task-1", goal="保护手工文件")
        self.vault.mkdir()
        home = self.vault / HOME_FILENAME
        home.write_text("# 手工维护的首页\n", encoding="utf-8", newline="\n")

        with self.assertRaises(ManualFileError):
            generate_task_home(
                self.database,
                self.vault,
                project_ids={"项目甲"},
                generated_at=GENERATED_AT,
            )
        self.assertEqual(home.read_text(encoding="utf-8"), "# 手工维护的首页\n")
        self.assertFalse((self.vault / "任务").exists())

        home.unlink()
        generate_task_home(
            self.database,
            self.vault,
            project_ids={"项目甲"},
            generated_at=GENERATED_AT,
        )
        generated = home.read_bytes()
        home.write_bytes(generated + "手工补充\n".encode("utf-8"))
        modified = home.read_bytes()
        with self.assertRaises(ManualFileError):
            generate_task_home(
                self.database,
                self.vault,
                project_ids={"项目甲"},
                generated_at=GENERATED_AT,
            )
        self.assertEqual(home.read_bytes(), modified)

    def test_rejects_manual_detail_page_before_writing_home(self) -> None:
        self.create_task("task-1", goal="保护任务详情")
        detail_dir = self.vault / "任务" / "项目甲"
        detail_dir.mkdir(parents=True)
        detail = detail_dir / "task-1.md"
        detail.write_text("# 手工任务详情\n", encoding="utf-8")

        with self.assertRaises(ManualFileError):
            generate_task_home(
                self.database,
                self.vault,
                project_ids={"项目甲"},
                generated_at=GENERATED_AT,
            )

        self.assertFalse((self.vault / HOME_FILENAME).exists())
        self.assertEqual(detail.read_text(encoding="utf-8"), "# 手工任务详情\n")

    def test_rejects_unsafe_vault_locations(self) -> None:
        with TaskStore(self.database):
            pass
        file_path = self.root / "not-a-directory"
        file_path.write_text("x", encoding="utf-8")
        with self.assertRaises(UnsafeVaultError):
            generate_task_home(self.database, file_path, generated_at=GENERATED_AT)

        repository_root = Path(__file__).resolve().parents[1]
        inside_repository = repository_root / "vault-issue-8-should-not-be-created"
        with self.assertRaises(UnsafeVaultError):
            generate_task_home(self.database, inside_repository, generated_at=GENERATED_AT)
        self.assertFalse(inside_repository.exists())

    def test_rejects_path_escape_from_database_before_creating_vault(self) -> None:
        self.create_task("../逃逸", project_id="项目甲")

        with self.assertRaises(UnsafeTaskPathError):
            generate_task_home(
                self.database,
                self.vault,
                project_ids={"项目甲"},
                generated_at=GENERATED_AT,
            )

        self.assertFalse(self.vault.exists())
        self.assertFalse((self.root / "逃逸.md").exists())

    def test_containment_check_rejects_target_outside_vault(self) -> None:
        self.vault.mkdir()
        outside = self.root / "outside.md"

        with self.assertRaises(UnsafeTaskPathError):
            task_home_module._assert_within_vault(self.vault, outside)
        self.assertFalse(outside.exists())

    def test_rejects_symlink_that_escapes_vault(self) -> None:
        self.create_task("task-1")
        self.vault.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        link = self.vault / "任务"
        try:
            link.symlink_to(outside, target_is_directory=True)
        except OSError as error:
            self.skipTest(f"当前环境不能创建目录符号链接: {error}")

        with self.assertRaises(UnsafeTaskPathError):
            generate_task_home(
                self.database,
                self.vault,
                project_ids={"项目甲"},
                generated_at=GENERATED_AT,
            )

        self.assertEqual(list(outside.iterdir()), [])

    def test_atomic_replace_failure_keeps_old_home_and_leaves_no_temp_file(self) -> None:
        self.create_task("task-1", goal="原子写入")
        generate_task_home(
            self.database,
            self.vault,
            project_ids={"项目甲"},
            generated_at=GENERATED_AT,
        )
        original = (self.vault / HOME_FILENAME).read_bytes()
        real_replace = os.replace

        def replace_failing_home(source: object, destination: object) -> None:
            if Path(destination).resolve(strict=False) == (self.vault / HOME_FILENAME).resolve():
                raise OSError("模拟首页替换失败")
            real_replace(source, destination)

        with patch("continuum.obsidian.home.os.replace", side_effect=replace_failing_home):
            with self.assertRaises(OSError):
                generate_task_home(
                    self.database,
                    self.vault,
                    project_ids={"项目甲"},
                    generated_at="2026-12-22T10:00:00+00:00",
                )

        self.assertEqual((self.vault / HOME_FILENAME).read_bytes(), original)
        self.assertEqual(list(self.vault.rglob("*.tmp")), [])

    def test_project_snapshot_page_links_statistics_and_current_work(self) -> None:
        with TaskStore(self.database) as store:
            store.create_task(
                "任务-推进",
                "项目甲",
                "实现项目快照",
                actor="用户",
                owner="小明",
                next_action="先写统计",
            )
            store.transition_task(
                "任务-推进",
                "in_progress",
                expected_revision=1,
                actor="开发代理",
                next_action="编写项目页",
            )
            store.create_task("任务-阻塞", "项目甲", "接入依赖", actor="用户")
            store.transition_task(
                "任务-阻塞",
                "blocked",
                expected_revision=1,
                actor="开发代理",
                reason="等待接口权限",
                next_action="联系接口负责人",
                evidence_refs=["ev-project-001"],
            )
            store.create_task(
                "任务-待办",
                "项目甲",
                "补齐回归测试",
                actor="用户",
                next_action="运行完整测试",
            )

        report = generate_task_home(
            self.database,
            self.vault,
            project_ids={"项目甲"},
            generated_at=GENERATED_AT,
        )

        project_page = self.vault / "项目" / "项目甲.md"
        task_one = self.vault / "任务" / "项目甲" / "任务-推进.md"
        self.assertTrue(project_page.is_file())
        self.assertTrue(task_one.is_file())
        self.assertEqual(report.project_count, 1)
        self.assertEqual(report.project_snapshot_count, 1)
        page = project_page.read_text(encoding="utf-8")
        self.assertTrue(page.startswith("---\n"))
        self.assertIn("continuum_kind: project-page\n", page)
        self.assertIn("continuum_sha256: ", page)
        self.assertNotIn("<!-- continuum:", page)
        for expected in (
            "# 项目：项目甲",
            "task_count: 3",
            "active_count: 2",
            "blocked_count: 1",
            "| 任务总数 | 3 |",
            "| 活跃中 | 2 |",
            "| 已阻塞 | 1 |",
            "[[任务/项目甲/任务-推进\\|任务-推进]]",
            "[[任务/项目甲/任务-阻塞\\|任务-阻塞]]",
            "[[任务/项目甲/任务-待办\\|任务-待办]]",
            "编写项目页",
            "等待接口权限",
            "联系接口负责人",
            "运行完整测试",
            "ev-project-001",
            "#证据引用",
            "[[00 首页|返回指挥中心]]",
        ):
            self.assertIn(expected, page)
        focus_section = page.split("> [!focus]", 1)[1].split("## 全部任务", 1)[0]
        self.assertIn("任务-推进", focus_section)
        self.assertIn("等待接口权限", focus_section)
        home = (self.vault / HOME_FILENAME).read_text(encoding="utf-8")
        self.assertIn("[[项目/项目甲\\|项目甲]]", home)
        self.assertIn("## 项目指挥台", home)
        detail = task_one.read_text(encoding="utf-8")
        self.assertIn("[[项目/项目甲|返回项目快照]]", detail)

    def test_scope_allowlist_is_exact_and_default_exports_no_projects(self) -> None:
        self.create_task("任务-甲", project_id="项目甲", goal="允许导出的任务")
        self.create_task("任务-私密", project_id="项目甲-私密", goal="范围外任务")
        self.create_task("任务-乙", project_id="项目乙", goal="另一个项目")

        default_vault = self.root / "vault-default"
        default_report = generate_task_home(
            self.database,
            default_vault,
            generated_at=GENERATED_AT,
        )
        self.assertEqual(default_report.task_count, 0)
        self.assertEqual(default_report.project_count, 0)
        self.assertEqual(default_report.written_files, 6)
        self.assertEqual(default_report.scope["project_ids"], [])
        self.assertEqual(default_report.scope["matched_project_ids"], [])
        self.assertEqual(
            {path.name for path in default_vault.glob("*.md")},
            {HOME_FILENAME, "覆盖报告.md"},
        )

        scoped_vault = self.root / "vault-scoped"
        scoped_report = generate_task_home(
            self.database,
            scoped_vault,
            scope={"project_ids": ["项目甲"]},
            generated_at=GENERATED_AT,
        )
        self.assertEqual(scoped_report.task_count, 1)
        self.assertEqual(scoped_report.project_count, 1)
        self.assertEqual(scoped_report.scope["project_ids"], ["项目甲"])
        self.assertEqual(scoped_report.scope["matched_project_ids"], ["项目甲"])
        scoped_text = "\n".join(
            path.read_text(encoding="utf-8") for path in scoped_vault.rglob("*.md")
        )
        self.assertIn("任务-甲", scoped_text)
        self.assertNotIn("任务-私密", scoped_text)
        self.assertNotIn("任务-乙", scoped_text)
        self.assertFalse((scoped_vault / "项目" / "项目甲-私密.md").exists())
        self.assertFalse((scoped_vault / "项目" / "项目乙.md").exists())

        prefix_vault = self.root / "vault-prefix-boundary"
        prefix_report = generate_task_home(
            self.database,
            prefix_vault,
            project_ids="项目甲",
            generated_at=GENERATED_AT,
        )
        self.assertEqual(prefix_report.task_count, 1)
        self.assertEqual(prefix_report.scope["project_ids"], ["项目甲"])
        self.assertFalse((prefix_vault / "项目" / "项目甲-私密.md").exists())

        all_vault = self.root / "vault-all"
        all_report = generate_task_home(
            self.database,
            all_vault,
            scope="all",
            generated_at=GENERATED_AT,
        )
        self.assertEqual(all_report.task_count, 3)
        self.assertEqual(all_report.project_count, 3)
        self.assertEqual(all_report.scope["mode"], "all")
        self.assertEqual(
            all_report.scope["matched_project_ids"],
            sorted(["项目甲", "项目甲-私密", "项目乙"]),
        )

    def test_scope_boundaries_reject_invalid_scope_and_do_not_read_denied_paths(self) -> None:
        self.create_task("任务-允许", project_id="项目甲", goal="可安全导出")
        self.create_task("../逃逸", project_id="项目乙", goal="范围外危险路径")

        allowed_vault = self.root / "vault-allowed"
        report = generate_task_home(
            self.database,
            allowed_vault,
            project_ids={"项目甲"},
            generated_at=GENERATED_AT,
        )
        self.assertEqual(report.task_count, 1)
        self.assertIn("任务-允许", (allowed_vault / HOME_FILENAME).read_text(encoding="utf-8"))
        self.assertFalse((allowed_vault / "项目" / "项目乙.md").exists())

        all_vault = self.root / "vault-all-rejected"
        with self.assertRaises(UnsafeTaskPathError):
            generate_task_home(
                self.database,
                all_vault,
                scope="all",
                generated_at=GENERATED_AT,
            )
        self.assertFalse(all_vault.exists())

        invalid_scope_vault = self.root / "vault-invalid-scope"
        with self.assertRaises(UnsafeTaskPathError):
            generate_task_home(
                self.database,
                invalid_scope_vault,
                project_ids={"../项目乙"},
                generated_at=GENERATED_AT,
            )
        self.assertFalse(invalid_scope_vault.exists())

        for bad_scope in (
            {"mode": "unknown"},
            {"mode": "all", "project_ids": ["项目甲"]},
            [1],
            "",
        ):
            with self.subTest(scope=bad_scope):
                with self.assertRaises((InvalidScopeError, UnsafeTaskPathError)):
                    generate_task_home(
                        self.database,
                        invalid_scope_vault,
                        scope=bad_scope,
                        generated_at=GENERATED_AT,
                    )
        self.assertFalse(invalid_scope_vault.exists())

        with self.assertRaises(InvalidScopeError):
            generate_task_home(
                self.database,
                invalid_scope_vault,
                scope="all",
                project_ids=["项目甲"],
                generated_at=GENERATED_AT,
            )

    def test_scope_narrowing_removes_stale_views_and_preserves_manual_files(self) -> None:
        self.create_task("任务-甲", project_id="项目甲")
        self.create_task("任务-乙", project_id="项目乙")
        first = generate_task_home(
            self.database,
            self.vault,
            scope="all",
            generated_at=GENERATED_AT,
        )
        self.assertEqual(first.project_count, 2)
        manual_generated = self.vault / "任务" / "人工备注.md"
        manual_generated.write_text("# 人工备注\n", encoding="utf-8", newline="\n")

        handwritten = self.root / "handwritten"
        handwritten.mkdir()
        handwritten_note = handwritten / "长期笔记.md"
        handwritten_note.write_text("# 手写内容\n", encoding="utf-8", newline="\n")
        before_handwritten = handwritten_note.read_bytes()

        narrowed = generate_task_home(
            self.database,
            self.vault,
            handwritten_dir=handwritten,
            project_ids={"项目甲"},
            generated_at=GENERATED_AT,
        )

        self.assertTrue(narrowed.changed)
        self.assertEqual(narrowed.removed_files, 2)
        self.assertTrue((self.vault / "项目" / "项目甲.md").is_file())
        self.assertTrue((self.vault / "任务" / "项目甲" / "任务-甲.md").is_file())
        self.assertFalse((self.vault / "项目" / "项目乙.md").exists())
        self.assertFalse((self.vault / "任务" / "项目乙" / "任务-乙.md").exists())
        self.assertEqual(manual_generated.read_text(encoding="utf-8"), "# 人工备注\n")
        self.assertEqual(handwritten_note.read_bytes(), before_handwritten)
        self.assertEqual([path.name for path in handwritten.iterdir()], ["长期笔记.md"])

        repeat = generate_task_home(
            self.database,
            self.vault,
            handwritten_dir=handwritten,
            project_ids={"项目甲"},
            generated_at=GENERATED_AT,
        )
        self.assertFalse(repeat.changed)
        self.assertEqual(repeat.written_files, 0)
        self.assertEqual(repeat.removed_files, 0)

    def test_concurrent_sync_to_same_directory_can_retry_with_a_new_scope(self) -> None:
        self.create_task("任务-甲", project_id="项目甲")
        self.create_task("任务-乙", project_id="项目乙")
        first_scanned = Event()
        allow_first_to_finish = Event()
        scan = task_home_module._find_stale_generated_files

        def pause_after_scan(generated, planned_keys):
            stale_files = scan(generated, planned_keys)
            first_scanned.set()
            if not allow_first_to_finish.wait(10):
                raise TimeoutError("第一个同步未恢复运行")
            return stale_files

        with ThreadPoolExecutor(max_workers=1) as executor:
            with patch.object(task_home_module, "_find_stale_generated_files", pause_after_scan):
                first = executor.submit(generate_task_home, self.database, self.vault, project_ids=["项目甲"])
                try:
                    self.assertTrue(first_scanned.wait(10))
                    with self.assertRaisesRegex(TaskHomeError, "无法锁定生成目录"):
                        generate_task_home(self.database, self.vault, project_ids=["项目乙"])
                finally:
                    allow_first_to_finish.set()
                self.assertEqual(first.result().task_count, 1)

        report = generate_task_home(self.database, self.vault, project_ids=["项目乙"])
        self.assertEqual(report.removed_files, 2)
        self.assertEqual([path.stem for path in (self.vault / "项目").glob("*.md")], ["项目乙"])
        self.assertEqual([path.stem for path in (self.vault / "任务").rglob("*.md")], ["任务-乙"])

    def test_refuses_to_replace_or_remove_a_page_edited_after_the_scan(self) -> None:
        self.create_task("任务-甲", project_id="项目甲")
        self.create_task("任务-乙", project_id="项目乙")
        scan = task_home_module._find_stale_generated_files
        for relative_page in (Path(HOME_FILENAME), Path("任务/项目乙/任务-乙.md")):
            with self.subTest(page=relative_page):
                generated = self.root / relative_page.stem
                generate_task_home(self.database, generated, scope="all")
                edited_page = generated / relative_page
                edited = edited_page.read_bytes() + "\n手写修改\n".encode("utf-8")

                def save_after_scan(generated_dir, planned_keys):
                    stale_files = scan(generated_dir, planned_keys)
                    edited_page.write_bytes(edited)
                    return stale_files

                with patch.object(task_home_module, "_find_stale_generated_files", save_after_scan):
                    with self.assertRaisesRegex(ManualFileError, "同步期间文件已被修改"):
                        generate_task_home(self.database, generated, project_ids=["项目甲"])
                self.assertEqual(edited_page.read_bytes(), edited)
                self.assertEqual(list(generated.rglob("*.tmp")), [])

    def test_scope_narrowing_preserves_pages_resaved_with_crlf(self) -> None:
        self.create_task("任务-甲", project_id="项目甲")
        self.create_task("任务-乙", project_id="项目乙")
        generate_task_home(self.database, self.vault, scope="all")
        edited_page = self.vault / "任务" / "项目乙" / "任务-乙.md"
        edited = edited_page.read_bytes().replace(b"\n", b"\r\n")
        edited_page.write_bytes(edited)

        report = generate_task_home(self.database, self.vault, project_ids=["项目甲"])

        self.assertEqual(report.removed_files, 1)
        self.assertEqual(edited_page.read_bytes(), edited)

    def test_handwritten_directory_is_boundary_only_and_never_created(self) -> None:
        self.create_task("任务-甲", project_id="项目甲")
        generated = self.root / "generated-boundary"
        missing_handwritten = self.root / "missing-handwritten"

        report = generate_task_home(
            self.database,
            generated,
            handwritten_dir=missing_handwritten,
            project_ids={"项目甲"},
            generated_at=GENERATED_AT,
        )
        self.assertEqual(report.handwritten_dir, missing_handwritten.resolve())
        self.assertFalse(missing_handwritten.exists())

        handwritten = self.root / "existing-handwritten"
        handwritten.mkdir()
        note = handwritten / "note.md"
        note.write_text("手写原文\n", encoding="utf-8")
        generate_task_home(
            self.database,
            generated,
            handwritten_dir=handwritten,
            project_ids={"项目甲"},
            generated_at=GENERATED_AT,
        )
        self.assertEqual(note.read_text(encoding="utf-8"), "手写原文\n")
        self.assertFalse(any(path.name.endswith(".tmp") for path in handwritten.rglob("*")))

        cases = [
            (self.root / "same-dir", self.root / "same-dir"),
            (self.root / "nested-generated", self.root / "nested-generated" / "manual"),
            (self.root / "manual-root" / "generated", self.root / "manual-root"),
        ]
        for generated_dir, handwritten_dir in cases:
            with self.subTest(generated=generated_dir, handwritten=handwritten_dir):
                with self.assertRaises(UnsafeVaultError):
                    generate_task_home(
                        self.database,
                        generated_dir,
                        handwritten_dir=handwritten_dir,
                        project_ids={"项目甲"},
                        generated_at=GENERATED_AT,
                    )
                self.assertFalse(generated_dir.exists())

        file_path = self.root / "not-a-handwritten-directory"
        file_path.write_text("x", encoding="utf-8")
        with self.assertRaises(UnsafeVaultError):
            generate_task_home(
                self.database,
                self.root / "other-generated",
                handwritten_dir=file_path,
                project_ids={"项目甲"},
                generated_at=GENERATED_AT,
            )

    def test_rejects_configured_repository_paths_as_generated_directory(self) -> None:
        self.create_task("任务-甲", project_id="项目甲")
        container = self.root / "code-container"
        repository = container / "source-repository"
        repository.mkdir(parents=True)
        marker = repository / "source.py"
        marker.write_text("VALUE = 1\n", encoding="utf-8")

        for generated_dir in (repository, repository / "generated", container):
            with self.subTest(generated_dir=generated_dir):
                with self.assertRaises(UnsafeVaultError):
                    generate_task_home(
                        self.database,
                        generated_dir,
                        repository_root=repository,
                        project_ids={"项目甲"},
                        generated_at=GENERATED_AT,
                    )
                self.assertFalse((repository / "generated").exists())
                self.assertEqual(marker.read_text(encoding="utf-8"), "VALUE = 1\n")

        safe_generated = self.root / "safe-generated"
        report = generate_task_home(
            self.database,
            safe_generated,
            repository_root=repository,
            project_ids={"项目甲"},
            generated_at=GENERATED_AT,
        )
        self.assertEqual(report.repository_root, repository.resolve())
        self.assertTrue((safe_generated / HOME_FILENAME).is_file())

    def test_installed_module_detects_source_repository_from_cwd_and_target(self) -> None:
        self.create_task("任务-甲")
        repository = self.root / "continuum-source"
        (repository / "src" / "continuum").mkdir(parents=True)
        (repository / "pyproject.toml").touch()
        installed_module = self.root / "site-packages" / "continuum" / "obsidian" / "home.py"
        with patch.object(task_home_module, "__file__", str(installed_module)):
            with patch.object(Path, "cwd", return_value=repository / "src"):
                report = generate_task_home(self.database, self.vault, dry_run=True)
                self.assertEqual(report.repository_root, repository.resolve())
                with self.assertRaises(UnsafeVaultError):
                    generate_task_home(self.database, self.root, dry_run=True)
            with patch.object(Path, "cwd", return_value=self.root):
                with self.assertRaises(UnsafeVaultError):
                    generate_task_home(self.database, repository / "views", dry_run=True)

    def test_one_sync_updates_status_and_next_action_and_default_time_is_stable(self) -> None:
        self.create_task(
            "任务-甲",
            project_id="项目甲",
            goal="验证一次同步更新",
            next_action="旧计划",
        )
        generated = self.root / "stable-generated"
        first = generate_task_home(
            self.database,
            generated,
            project_ids={"项目甲"},
        )
        first_bytes = {
            path.relative_to(generated).as_posix(): path.read_bytes()
            for path in generated.rglob("*.md")
        }
        second = generate_task_home(
            self.database,
            generated,
            project_ids={"项目甲"},
        )
        self.assertFalse(second.changed)
        self.assertEqual(second.written_files, 0)
        self.assertEqual(second.generated_at, first.generated_at)
        self.assertEqual(
            {
                path.relative_to(generated).as_posix(): path.read_bytes()
                for path in generated.rglob("*.md")
            },
            first_bytes,
        )

        with TaskStore(self.database) as store:
            store.update_task(
                "任务-甲",
                expected_revision=1,
                actor="用户",
                next_action="新计划",
            )
            store.transition_task(
                "任务-甲",
                "in_progress",
                expected_revision=2,
                actor="用户",
                next_action="执行新计划",
            )

        synced = generate_task_home(
            self.database,
            generated,
            project_ids={"项目甲"},
        )
        self.assertTrue(synced.changed)
        self.assertEqual(synced.written_files, 3)
        home = (generated / HOME_FILENAME).read_text(encoding="utf-8")
        project = (generated / "项目" / "项目甲.md").read_text(encoding="utf-8")
        detail = (generated / "任务" / "项目甲" / "任务-甲.md").read_text(encoding="utf-8")
        for content in (home, project, detail):
            self.assertIn("#ct/active", content)
            self.assertIn("执行新计划", content)
            self.assertNotIn("旧计划", content)
        self.assertIn("in_progress", home)
        self.assertIn("in_progress", detail)

    def test_write_failure_can_be_retried_without_corrupting_views(self) -> None:
        self.create_task(
            "任务-甲",
            project_id="项目甲",
            goal="验证失败恢复",
            next_action="旧下一步",
        )
        generated = self.root / "recover-generated"
        generate_task_home(
            self.database,
            generated,
            project_ids={"项目甲"},
            generated_at=GENERATED_AT,
        )
        project_path = generated / "项目" / "项目甲.md"
        home_path = generated / HOME_FILENAME
        old_project = project_path.read_bytes()
        old_home = home_path.read_bytes()
        with TaskStore(self.database) as store:
            store.update_task(
                "任务-甲",
                expected_revision=1,
                actor="用户",
                next_action="恢复后的下一步",
            )

        real_replace = os.replace

        def replace_failing_project(source: object, destination: object) -> None:
            if Path(destination).resolve(strict=False) == project_path.resolve():
                raise OSError("模拟项目页替换失败")
            real_replace(source, destination)

        retry_time = "2026-12-22T11:00:00+00:00"
        with patch("continuum.obsidian.home.os.replace", side_effect=replace_failing_project):
            with self.assertRaises(OSError):
                generate_task_home(
                    self.database,
                    generated,
                    project_ids={"项目甲"},
                    generated_at=retry_time,
                )

        self.assertEqual(project_path.read_bytes(), old_project)
        self.assertEqual(home_path.read_bytes(), old_home)
        self.assertEqual(list(generated.rglob("*.tmp")), [])

        retried = generate_task_home(
            self.database,
            generated,
            project_ids={"项目甲"},
            generated_at=retry_time,
        )
        self.assertTrue(retried.changed)
        self.assertGreaterEqual(retried.written_files, 2)
        self.assertEqual(list(generated.rglob("*.tmp")), [])
        for path in (
            home_path,
            project_path,
            generated / "任务" / "项目甲" / "任务-甲.md",
        ):
            self.assertIn("恢复后的下一步", path.read_text(encoding="utf-8"))
            self.assertFalse(path.read_text(encoding="utf-8").startswith("# 手工"))

        final_repeat = generate_task_home(
            self.database,
            generated,
            project_ids={"项目甲"},
            generated_at=retry_time,
        )
        self.assertFalse(final_repeat.changed)
        self.assertEqual(final_repeat.written_files, 0)
        self.assertEqual(list(generated.rglob("*.tmp")), [])

    def test_evidence_ids_are_verbatim_and_only_known_view_layers_exist(self) -> None:
        with TaskStore(self.database) as store:
            store.create_task(
                "任务-甲",
                "项目甲",
                "核对证据引用",
                actor="用户",
                evidence_refs=["ev:raw|id#001"],
            )
        connection = sqlite3.connect(self.database)
        try:
            connection.execute("CREATE TABLE evidence_probe (content TEXT NOT NULL)")
            connection.execute(
                "INSERT INTO evidence_probe (content) VALUES (?)",
                ("绝密证据正文不得进入任何视图",),
            )
            connection.commit()
        finally:
            connection.close()

        generated = self.root / "evidence-generated"
        generate_task_home(
            self.database,
            generated,
            project_ids={"项目甲"},
            generated_at=GENERATED_AT,
        )
        relative_files = {
            path.relative_to(generated).as_posix() for path in generated.rglob("*.md")
        }
        self.assertEqual(
            relative_files,
            {
                HOME_FILENAME,
                "覆盖报告.md",
                "项目/项目甲.md",
                "任务/项目甲/任务-甲.md",
                "视图/活跃度.md",
            },
        )
        base_files = {path.relative_to(generated).as_posix() for path in generated.rglob("*.base")}
        self.assertEqual(base_files, {"视图/任务.base", "视图/项目.base", "视图/时间线.base"})
        self.assertFalse(any("记忆" in name or "审核队列" in name for name in relative_files))
        for path in generated.rglob("*.md"):
            text = path.read_text(encoding="utf-8")
            if path.name not in {"覆盖报告.md", "活跃度.md", HOME_FILENAME}:
                self.assertIn("ev:raw|id#001", text)
                self.assertIn("证据引用", text)
            self.assertNotIn("绝密证据正文不得进入任何视图", text)

    def load_handoffs(self) -> list[Handoff]:
        with TaskStore(self.database) as store:
            return [
                store.get_handoff(task.task_id)
                for task in store.list_tasks(limit=100)
            ]


class TaskHomeCliTests(unittest.TestCase):
    def setUp(self) -> None:
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(root)
        self.database = self.root / "tasks.db"
        self.vault = self.root / "vault"
        with TaskStore(self.database) as store:
            store.create_task(
                "任务-一",
                "项目甲",
                "验证 CLI 入口",
                actor="用户",
                next_action="运行命令",
            )

    def run_cli(self, *arguments: str) -> tuple[int, str, str]:
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = main(list(arguments))
        return code, output.getvalue(), errors.getvalue()

    def test_cli_json_generation_and_repeat(self) -> None:
        code, output, errors = self.run_cli(
            "obsidian",
            "task-home",
            "--db",
            str(self.database),
            "--vault",
            str(self.vault),
            "--project-id",
            "项目甲",
            "--generated-at",
            GENERATED_AT,
            "--json",
        )

        self.assertEqual(code, 0, errors)
        report = json.loads(output)
        self.assertEqual(report["task_count"], 1)
        self.assertEqual(report["project_count"], 1)
        self.assertTrue(report["changed"])
        self.assertEqual(report["written_files"], 8)
        self.assertEqual(
            report["scope"]["project_ids"],
            ["项目甲"],
        )
        self.assertEqual(Path(report["home_path"]), (self.vault / HOME_FILENAME).resolve())
        self.assertTrue((self.vault / HOME_FILENAME).is_file())

        code, output, errors = self.run_cli(
            "obsidian",
            "task-home",
            "--db",
            str(self.database),
            "--vault",
            str(self.vault),
            "--project-id",
            "项目甲",
            "--generated-at",
            GENERATED_AT,
            "--json",
        )
        self.assertEqual(code, 0, errors)
        repeat = json.loads(output)
        self.assertFalse(repeat["changed"])
        self.assertEqual(repeat["written_files"], 0)

    def test_cli_dry_run_does_not_create_vault(self) -> None:
        code, output, errors = self.run_cli(
            "obsidian",
            "task-home",
            "--db",
            str(self.database),
            "--vault",
            str(self.vault),
            "--project-id",
            "项目甲",
            "--generated-at",
            GENERATED_AT,
            "--dry-run",
            "--json",
        )

        self.assertEqual(code, 0, errors)
        report = json.loads(output)
        self.assertTrue(report["dry_run"])
        self.assertTrue(report["changed"])
        self.assertEqual(report["task_count"], 1)
        self.assertEqual(report["written_files"], 0)
        self.assertFalse(self.vault.exists())

    def test_cli_scope_default_allowlist_and_explicit_all_are_reported(self) -> None:
        with TaskStore(self.database) as store:
            store.create_task("任务-乙", "项目乙", "范围内外检查", actor="用户")

        default_vault = self.root / "cli-default-scope"
        code, output, errors = self.run_cli(
            "obsidian",
            "task-home",
            "--db",
            str(self.database),
            "--generated-dir",
            str(default_vault),
            "--generated-at",
            GENERATED_AT,
            "--json",
        )
        self.assertEqual(code, 0, errors)
        default_report = json.loads(output)
        self.assertEqual(default_report["task_count"], 0)
        self.assertEqual(default_report["project_count"], 0)
        self.assertEqual(default_report["scope"]["project_ids"], [])
        self.assertEqual(default_report["scope"]["matched_project_ids"], [])

        scoped_vault = self.root / "cli-scoped"
        code, output, errors = self.run_cli(
            "obsidian",
            "task-home",
            "--db",
            str(self.database),
            "--generated-dir",
            str(scoped_vault),
            "--scope",
            "project:项目甲",
            "--generated-at",
            GENERATED_AT,
            "--json",
        )
        self.assertEqual(code, 0, errors)
        scoped_report = json.loads(output)
        self.assertEqual(scoped_report["task_count"], 1)
        self.assertEqual(scoped_report["scope"]["project_ids"], ["项目甲"])
        self.assertEqual(scoped_report["scope"]["matched_project_ids"], ["项目甲"])
        self.assertFalse((scoped_vault / "项目" / "项目乙.md").exists())

        all_vault = self.root / "cli-all-projects"
        code, output, errors = self.run_cli(
            "obsidian",
            "task-home",
            "--db",
            str(self.database),
            "--generated-dir",
            str(all_vault),
            "--all-projects",
            "--generated-at",
            GENERATED_AT,
            "--json",
        )
        self.assertEqual(code, 0, errors)
        all_report = json.loads(output)
        self.assertEqual(all_report["task_count"], 2)
        self.assertEqual(all_report["project_count"], 2)
        self.assertEqual(all_report["scope"]["mode"], "all")
        self.assertEqual(
            all_report["scope"]["matched_project_ids"],
            sorted(["项目甲", "项目乙"]),
        )

    def test_cli_rejects_scope_boundaries_and_conflicting_flags(self) -> None:
        cases = [
            ["--scope", "all", "--project-id", "项目甲"],
            ["--scope", "../项目甲"],
            ["--scope", "project:"],
        ]
        for index, scope_args in enumerate(cases):
            with self.subTest(scope_args=scope_args):
                generated = self.root / f"cli-rejected-{index}"
                code, output, errors = self.run_cli(
                    "obsidian",
                    "task-home",
                    "--db",
                    str(self.database),
                    "--generated-dir",
                    str(generated),
                    *scope_args,
                )
                self.assertEqual(code, 2)
                self.assertEqual(output, "")
                self.assertIn("错误", errors)
                self.assertFalse(generated.exists())

    def test_cli_reports_separate_configuration_and_scope_in_json_and_text(self) -> None:
        repository = self.root / "cli-source-repository"
        repository.mkdir()
        generated = self.root / "cli-generated"
        handwritten = self.root / "cli-handwritten"

        code, output, errors = self.run_cli(
            "obsidian",
            "task-home",
            "--db",
            str(self.database),
            "--generated-dir",
            str(generated),
            "--handwritten-dir",
            str(handwritten),
            "--repository-root",
            str(repository),
            "--project-id",
            "项目甲",
            "--generated-at",
            GENERATED_AT,
            "--json",
        )
        self.assertEqual(code, 0, errors)
        report = json.loads(output)
        self.assertEqual(Path(report["generated_dir"]), generated.resolve())
        self.assertEqual(Path(report["handwritten_dir"]), handwritten.resolve())
        self.assertEqual(Path(report["repository_root"]), repository.resolve())
        self.assertEqual(report["scope"]["project_ids"], ["项目甲"])
        self.assertFalse(handwritten.exists())
        self.assertEqual(list(repository.iterdir()), [])

        code, output, errors = self.run_cli(
            "obsidian",
            "task-home",
            "--db",
            str(self.database),
            "--generated-dir",
            str(generated),
            "--handwritten-dir",
            str(handwritten),
            "--repository-root",
            str(repository),
            "--project-id",
            "项目甲",
            "--generated-at",
            GENERATED_AT,
        )
        self.assertEqual(code, 0, errors)
        self.assertIn("scope=project_allowlist(项目甲)", output)

        code, output, errors = self.run_cli(
            "obsidian",
            "task-home",
            "--db",
            str(self.database),
            "--generated-dir",
            str(repository),
            "--repository-root",
            str(repository),
            "--project-id",
            "项目甲",
        )
        self.assertEqual(code, 2)
        self.assertEqual(output, "")
        self.assertIn("源码仓库", errors)
        self.assertEqual(list(repository.iterdir()), [])

    def test_cli_missing_database_returns_clear_error(self) -> None:
        missing = self.root / "missing.db"
        code, output, errors = self.run_cli(
            "obsidian",
            "task-home",
            "--db",
            str(missing),
            "--vault",
            str(self.vault),
            "--project-id",
            "项目甲",
        )

        self.assertEqual(code, 2)
        self.assertEqual(output, "")
        self.assertIn("错误", errors)
        self.assertIn("任务数据库不存在", errors)
        self.assertFalse(self.vault.exists())

    def test_cli_manual_file_returns_two_and_preserves_content(self) -> None:
        self.vault.mkdir()
        home = self.vault / HOME_FILENAME
        home.write_text("# 手工首页\n", encoding="utf-8")

        code, output, errors = self.run_cli(
            "obsidian",
            "task-home",
            "--db",
            str(self.database),
            "--vault",
            str(self.vault),
            "--project-id",
            "项目甲",
        )

        self.assertEqual(code, 2)
        self.assertEqual(output, "")
        self.assertIn("拒绝覆盖", errors)
        self.assertEqual(home.read_text(encoding="utf-8"), "# 手工首页\n")

    def test_cli_invalid_arguments_exit_two(self) -> None:
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            with self.assertRaises(SystemExit) as result:
                main(["obsidian"])
        self.assertEqual(result.exception.code, 2)

        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            with self.assertRaises(SystemExit) as result:
                main(["obsidian", "task-home", "--unknown-option"])
        self.assertEqual(result.exception.code, 2)

    def test_default_paths_follow_continuum_environment(self) -> None:
        with patch.dict(
            os.environ,
            {
                "CONTINUUM_TASK_DB": "D:/data/task-file.db",
                "CONTINUUM_DATA_DIR": "D:/data",
                "CONTINUUM_OBSIDIAN_DIR": "D:/vault-home",
            },
            clear=True,
        ):
            self.assertEqual(default_task_database_path(), Path("D:/data/task-file.db"))
            self.assertEqual(default_generated_dir(), Path("D:/vault-home"))
            self.assertEqual(default_vault_dir(), Path("D:/vault-home"))

        with patch.dict(
            os.environ,
            {
                "CONTINUUM_DATA_DIR": "D:/data",
                "CONTINUUM_OBSIDIAN_DIR": "D:/legacy-vault",
                "CONTINUUM_OBSIDIAN_GENERATED_DIR": "D:/generated-vault",
                "CONTINUUM_OBSIDIAN_HANDWRITTEN_DIR": "D:/handwritten-notes",
                "CONTINUUM_REPOSITORY_ROOT": "D:/source-repo",
            },
            clear=True,
        ):
            self.assertEqual(default_generated_dir(), Path("D:/generated-vault"))
            self.assertEqual(default_handwritten_dir(), Path("D:/handwritten-notes"))
            self.assertEqual(default_repository_root(), Path("D:/source-repo"))

        with patch.dict(os.environ, {"CONTINUUM_DATA_DIR": "D:/data"}, clear=True):
            self.assertEqual(default_task_database_path(), Path("D:/data/tasks.db"))
            self.assertEqual(default_vault_dir(), Path("D:/data/obsidian"))

        with patch.dict(os.environ, {}, clear=False):
            for key in (
                "CONTINUUM_TASK_DB",
                "CONTINUUM_DATA_DIR",
                "CONTINUUM_OBSIDIAN_DIR",
                "CONTINUUM_OBSIDIAN_GENERATED_DIR",
                "CONTINUUM_OBSIDIAN_HANDWRITTEN_DIR",
                "CONTINUUM_REPOSITORY_ROOT",
            ):
                os.environ.pop(key, None)
            self.assertEqual(
                default_task_database_path(),
                Path.home() / ".continuum" / "tasks.db",
            )
            self.assertEqual(
                default_vault_dir(),
                Path.home() / ".continuum" / "obsidian",
            )
            self.assertIsNone(default_handwritten_dir())
            self.assertIsNone(default_repository_root())

    def test_cli_css_snippet_generation_and_enable(self) -> None:
        snippet = self.vault / ".obsidian" / "snippets" / "continuum-linear.css"
        code, output, errors = self.run_cli(
            "obsidian",
            "css",
            "--snippet-path",
            str(snippet),
            "--enable",
            "--json",
        )
        self.assertEqual(code, 0, errors)
        payload = json.loads(output)
        self.assertTrue(payload["changed"])
        self.assertTrue(payload["enabled"])
        self.assertTrue(snippet.is_file())
        appearance = json.loads((self.vault / ".obsidian" / "appearance.json").read_text(encoding="utf-8"))
        self.assertIn("continuum-linear", appearance["enabledCssSnippets"])


def replay_bytes(path: Path) -> bytes:
    return path.read_bytes()


if __name__ == "__main__":
    unittest.main()
