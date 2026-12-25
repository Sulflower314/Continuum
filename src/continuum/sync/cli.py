"""Continuum 同步与自动调度命令行入口 (`ctm sync`)。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .config import (
    DEFAULT_SCHEDULE_INTERVAL_MINUTES,
    default_data_dir,
    load_sync_config,
    save_sync_config,
)
from .engine import refresh_control_panel, run_sync
from .scheduler import (
    get_schedule_status,
    install_schedule,
    run_schedule_now,
    uninstall_schedule,
)
from .state import load_sync_state


def _add_common_dir_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--data-dir",
        type=Path,
        help="数据目录，默认读取 CONTINUUM_DATA_DIR 或 ~/.continuum。",
    )
    parser.add_argument(
        "--generated-dir",
        type=Path,
        help="Obsidian 生成视图目录，默认读取同步配置或 CONTINUUM_OBSIDIAN_GENERATED_DIR。",
    )


def add_sync_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    sync = subparsers.add_parser(
        "sync",
        help="一键增量同步本地会话、Obsidian 控制面板、时间线与系统定时任务。",
    )
    _add_common_dir_args(sync)
    sync.add_argument("--source", action="append", help="仅同步指定来源（可重复指定）。")
    sync.add_argument("--trigger", choices=("manual", "schedule", "logon"), default="manual", help="触发方式标记。")
    ai_group = sync.add_mutually_exclusive_group()
    ai_group.add_argument("--ai-summary", action="store_true", help="强制本次同步执行 AI 摘要（不受每日一次限制）。")
    ai_group.add_argument("--no-ai", action="store_true", help="本次同步强制跳过 AI 摘要，仅离线刷新。")
    sync.add_argument("--force-report", action="store_true", help="即使没有新消息也强制刷新当月时间线报告。")
    sync.add_argument("--no-apply-panel", action="store_true", help="本次不读取 Obsidian 控制面板中的配置修改。")
    sync.add_argument("--dry-run", action="store_true", help="仅预览，不写入数据库、状态或视图。")
    sync.add_argument("--quiet", action="store_true", help="静默模式（适合定时任务后台运行）。")
    sync.add_argument("--json", action="store_true", help="以 JSON 输出同步报告。")

    commands = sync.add_subparsers(dest="sync_command")

    init = commands.add_parser("init", help="初始化同步配置并生成 Obsidian 同步控制面板。")
    _add_common_dir_args(init)
    init.add_argument("--handwritten-dir", type=Path, help="人工手写目录（用于写入边界保护）。")
    init.add_argument("--source", action="append", help="指定要启用的来源，默认全部 7 个本地源。")
    init.add_argument("--scope", default="all", help="Obsidian 任务导出范围（默认 all）。")
    init.add_argument("--project-id", action="append", dest="project_ids", help="指定导出项目白名单。")
    init.add_argument("--chatgpt-inbox-dir", type=Path, help="可选 ChatGPT 导出收件箱目录。")
    init.add_argument("--every", type=int, default=DEFAULT_SCHEDULE_INTERVAL_MINUTES, help="默认定时同步间隔（分钟，默认 15）。")
    init.add_argument("--no-on-logon", action="store_true", help="关闭开机登录后自动触发。")
    init.add_argument("--no-ai-daily-first", action="store_true", help="关闭每天首次开机自动触发 AI 摘要。")
    init.add_argument("--ai-base-url", help="OpenAI 兼容接口地址（不存 API Key）。")
    init.add_argument("--ai-model", help="AI 摘要模型名称。")
    init.add_argument("--ai-command", help="自定义外部 AI 命令。")
    init.add_argument("--auto-backup-daily", action="store_true", help="开启每天首次同步自动在线备份。")
    init.add_argument("--timezone", help="展示与按日分组时区（如 Asia/Shanghai）。")
    init.add_argument("--json", action="store_true")

    apply_cmd = commands.add_parser("apply", help="读取 Obsidian 控制面板中的改动，写回配置并同步更新定时任务。")
    _add_common_dir_args(apply_cmd)
    apply_cmd.add_argument("--no-schedule-sync", action="store_true", help="只写回配置，不自动修改系统定时任务。")
    apply_cmd.add_argument("--dry-run", action="store_true")
    apply_cmd.add_argument("--json", action="store_true")

    panel = commands.add_parser("panel", help="生成或刷新 Obsidian 同步控制面板（不重跑导入）。")
    _add_common_dir_args(panel)
    panel.add_argument("--no-apply-panel", action="store_true", help="跳过读取面板修改，直接按当前配置重绘。")
    panel.add_argument("--dry-run", action="store_true")
    panel.add_argument("--json", action="store_true")

    status = commands.add_parser("status", help="查看同步配置、上次运行状态和系统定时任务状态。")
    _add_common_dir_args(status)
    status.add_argument("--json", action="store_true")

    schedule = commands.add_parser("schedule", help="管理开机触发 + 定时自动同步的系统计划任务。")
    sched_cmds = schedule.add_subparsers(dest="schedule_command", required=True)

    sched_install = sched_cmds.add_parser("install", help="注册或更新系统定时同步任务（默认每 15 分钟 + 开机登录触发）。")
    _add_common_dir_args(sched_install)
    sched_install.add_argument("--every", type=int, help="同步间隔（分钟），默认读取配置（15 分钟）。")
    sched_install.add_argument("--no-on-logon", action="store_true", help="不添加开机登录触发器。")
    sched_install.add_argument("--dry-run", action="store_true", help="仅预览生成的计划任务定义，不写入系统。")
    sched_install.add_argument("--json", action="store_true")

    sched_status = sched_cmds.add_parser("status", help="查询系统定时同步任务状态。")
    _add_common_dir_args(sched_status)
    sched_status.add_argument("--json", action="store_true")

    sched_run = sched_cmds.add_parser("run-now", help="立即通过系统计划任务触发一次后台静默同步。")
    _add_common_dir_args(sched_run)
    sched_run.add_argument("--json", action="store_true")

    sched_uninstall = sched_cmds.add_parser("uninstall", help="卸载系统定时同步任务。")
    _add_common_dir_args(sched_uninstall)
    sched_uninstall.add_argument("--json", action="store_true")

    return sync


def _base_overrides(arguments: argparse.Namespace) -> dict[str, Any]:
    overrides: dict[str, Any] = {}
    if getattr(arguments, "generated_dir", None) is not None:
        overrides["generated_dir"] = str(arguments.generated_dir)
    if getattr(arguments, "source", None):
        overrides["sources"] = list(arguments.source)
    return overrides


def run_sync_command(arguments: argparse.Namespace) -> int:
    sub = getattr(arguments, "sync_command", None)
    data_dir = getattr(arguments, "data_dir", None)
    try:
        if sub is None:
            ai_mode = "force" if arguments.ai_summary else ("off" if arguments.no_ai else "auto")
            report = run_sync(
                data_dir,
                overrides=_base_overrides(arguments) or None,
                trigger=arguments.trigger,
                ai_mode=ai_mode,
                force_report=arguments.force_report,
                apply_panel=not arguments.no_apply_panel,
                dry_run=arguments.dry_run,
            )
            payload = report.to_dict()
            if arguments.json:
                print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
            elif not arguments.quiet:
                print(
                    f"同步完成（{report.status}）：新增 {report.total_new_messages} 条消息，"
                    f"月报{'已刷新 ' + str(report.timeline_report_id) if report.timeline_refreshed else '无变化跳过'}，"
                    f"AI={report.ai_mode}，耗时 {report.duration_ms} ms。"
                    f"控制面板：{report.control_panel_path}"
                )
            return 0 if report.status in {"ok", "skipped_locked", "skipped_disabled"} else 1

        if sub == "init":
            overrides: dict[str, Any] = _base_overrides(arguments)
            overrides["schedule_interval_minutes"] = arguments.every
            overrides["schedule_on_logon"] = not arguments.no_on_logon
            overrides["ai_daily_first"] = not arguments.no_ai_daily_first
            overrides["auto_backup_daily"] = bool(arguments.auto_backup_daily)
            if arguments.handwritten_dir is not None:
                overrides["handwritten_dir"] = str(arguments.handwritten_dir)
            if arguments.project_ids:
                overrides["project_ids"] = list(arguments.project_ids)
                overrides["scope"] = "project_allowlist"
            else:
                overrides["scope"] = arguments.scope
            if arguments.chatgpt_inbox_dir is not None:
                overrides["chatgpt_inbox_dir"] = str(arguments.chatgpt_inbox_dir)
            if arguments.ai_base_url is not None:
                overrides["ai_base_url"] = arguments.ai_base_url
            if arguments.ai_model is not None:
                overrides["ai_model"] = arguments.ai_model
            if arguments.ai_command is not None:
                overrides["ai_command"] = arguments.ai_command
            if arguments.timezone is not None:
                overrides["display_timezone"] = arguments.timezone

            config = load_sync_config(data_dir or default_data_dir(), overrides=overrides)
            cfg_path = save_sync_config(config)
            panel_info = refresh_control_panel(config.data_dir, apply_panel=False, sync_scheduler=False)
            result = {
                "config_path": str(cfg_path),
                "control_panel_path": panel_info["control_panel_path"],
                "config": config.to_dict(),
            }
            if arguments.json:
                print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            else:
                print(f"已初始化同步配置：{cfg_path}")
                print(f"已生成 Obsidian 控制面板：{panel_info['control_panel_path']}")
            return 0

        if sub in {"apply", "panel"}:
            info = refresh_control_panel(
                data_dir,
                overrides=_base_overrides(arguments) or None,
                apply_panel=(True if sub == "apply" else not arguments.no_apply_panel),
                sync_scheduler=(not arguments.no_schedule_sync if sub == "apply" else False),
                dry_run=arguments.dry_run,
            )
            if arguments.json:
                print(json.dumps(info, ensure_ascii=False, sort_keys=True))
            else:
                applied_keys = ", ".join(sorted(info["panel_overrides_applied"].keys())) or "无变更"
                print(f"控制面板已更新：{info['control_panel_path']}（吸收配置：{applied_keys}）")
                if info["schedule_synced"]:
                    print(f"系统定时任务已同步：{info['schedule_synced']}")
                for warning in info["panel_warnings"]:
                    print(f"提示：{warning}", file=sys.stderr)
            return 0

        if sub == "status":
            config = load_sync_config(data_dir, overrides=_base_overrides(arguments) or None)
            state = load_sync_state(config.data_dir)
            sched = get_schedule_status(config)
            payload = {
                "config": config.to_dict(),
                "state": state.to_dict(),
                "schedule": sched.to_dict(),
            }
            if arguments.json:
                print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
            else:
                print(f"自动同步总开关：{'开启' if config.sync_enabled else '已暂停'}")
                print(
                    f"定时策略：每 {config.schedule_interval_minutes} 分钟"
                    + (" + 开机延迟 60 秒触发" if config.schedule_on_logon else "")
                    + f"（系统任务：{'已安装' if sched.installed else '未安装'}）"
                )
                print(
                    f"每日首次 AI 复盘：{'开启' if config.ai_daily_first else '关闭'}"
                    f"（最近完成日期：{state.last_ai_summary_date or '尚未运行'}）"
                )
                print(f"上次同步：{state.last_sync_at or '尚未执行'}（状态={state.last_sync_status}，新增={state.last_new_messages}）")
            return 0

        if sub == "schedule":
            config = load_sync_config(data_dir, overrides=_base_overrides(arguments) or None)
            sc = arguments.schedule_command
            if sc == "install":
                interval = arguments.every if arguments.every is not None else config.schedule_interval_minutes
                on_logon = False if arguments.no_on_logon else config.schedule_on_logon
                if not arguments.dry_run and (interval != config.schedule_interval_minutes or on_logon != config.schedule_on_logon):
                    config = load_sync_config(
                        config.data_dir,
                        overrides={**config.to_dict(), "schedule_interval_minutes": interval, "schedule_on_logon": on_logon},
                    )
                    save_sync_config(config)
                res = install_schedule(config, interval_minutes=interval, on_logon=on_logon, dry_run=arguments.dry_run)
                if not arguments.dry_run:
                    refresh_control_panel(config.data_dir, apply_panel=False, sync_scheduler=False)
                if arguments.json:
                    print(json.dumps(res, ensure_ascii=False, sort_keys=True))
                else:
                    mode = "预览" if arguments.dry_run else "已注册"
                    print(f"{mode}定时同步任务 {res['task_name']}：每 {interval} 分钟" + (" + 开机触发" if on_logon else ""))
                return 0
            if sc == "status":
                st = get_schedule_status(config).to_dict()
                if arguments.json:
                    print(json.dumps(st, ensure_ascii=False, sort_keys=True))
                else:
                    print(f"平台：{st['platform']} | 状态：{'已安装' if st['installed'] else '未安装'} | {st['detail']}")
                    if st.get("next_run"):
                        print(f"下次运行：{st['next_run']}")
                return 0
            if sc == "run-now":
                res = run_schedule_now(config)
                if arguments.json:
                    print(json.dumps(res, ensure_ascii=False, sort_keys=True))
                else:
                    print(f"已触发计划任务：{res['task_name']}")
                return 0
            if sc == "uninstall":
                res = uninstall_schedule(config)
                refresh_control_panel(config.data_dir, apply_panel=False, sync_scheduler=False)
                if arguments.json:
                    print(json.dumps(res, ensure_ascii=False, sort_keys=True))
                else:
                    print(f"定时同步任务卸载：{'已移除' if res.get('removed') else '未找到或未安装'}")
                return 0
    except (OSError, ValueError, RuntimeError) as error:
        print(f"错误: {error}", file=sys.stderr)
        return 2
    return 0
