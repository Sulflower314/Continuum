"""系统定时同步调度管理（Windows 原生 Task Scheduler 无黑框双触发器 + macOS/Linux 适配）。"""

from __future__ import annotations

import os
import platform
import shlex
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from .config import SyncConfig


WINDOWS_TASK_NAME = "ContinuumAutoSync"
MACOS_LABEL = "io.continuum.autosync"
CRON_MARKER = "# continuum-auto-sync"


def _no_window_kwargs() -> dict[str, int]:
    """Windows 下禁止子进程（如 schtasks）闪现命令行黑框。"""
    flag = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return {"creationflags": flag} if flag else {}


@dataclass(frozen=True)
class ScheduleStatus:
    platform: str
    installed: bool
    task_name: str
    interval_minutes: int
    on_logon: bool
    command: str
    detail: str
    next_run: str | None = None
    last_run: str | None = None
    last_result: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "installed": self.installed,
            "task_name": self.task_name,
            "interval_minutes": self.interval_minutes,
            "on_logon": self.on_logon,
            "command": self.command,
            "detail": self.detail,
            "next_run": self.next_run,
            "last_run": self.last_run,
            "last_result": self.last_result,
        }


def resolve_silent_python(executable: str | None = None) -> Path:
    """Windows 下优先定位同目录的 pythonw.exe，避免定时任务弹出命令行黑框。"""

    py = Path(executable or sys.executable).resolve()
    if os.name == "nt" and py.name.casefold() == "python.exe":
        pythonw = py.with_name("pythonw.exe")
        if pythonw.is_file():
            return pythonw
    return py


def _sync_args(config: SyncConfig, *, trigger: str = "schedule") -> list[str]:
    return [
        "-m",
        "continuum.cli",
        "sync",
        "--data-dir",
        str(config.data_dir.resolve()),
        "--trigger",
        trigger,
        "--quiet",
    ]


def build_windows_task_xml(
    config: SyncConfig,
    *,
    python_exe: Path | None = None,
    interval_minutes: int | None = None,
    on_logon: bool | None = None,
    start_boundary: str | None = None,
) -> str:
    """构造 Windows Task Scheduler XML（单任务同时支持开机登录延迟触发 + 每 N 分钟周期触发）。"""

    exe = python_exe or resolve_silent_python()
    interval = interval_minutes if interval_minutes is not None else config.schedule_interval_minutes
    enable_logon = config.schedule_on_logon if on_logon is None else on_logon
    args_str = subprocess.list2cmdline(_sync_args(config, trigger="schedule"))
    boundary = start_boundary or (datetime.now().replace(microsecond=0) + timedelta(minutes=1)).isoformat()

    triggers: list[str] = []
    if enable_logon:
        triggers.append(
            "    <LogonTrigger>\n"
            "      <Enabled>true</Enabled>\n"
            "      <Delay>PT60S</Delay>\n"
            "    </LogonTrigger>"
        )
    triggers.append(
        "    <TimeTrigger>\n"
        f"      <StartBoundary>{xml_escape(boundary)}</StartBoundary>\n"
        "      <Enabled>true</Enabled>\n"
        "      <Repetition>\n"
        f"        <Interval>PT{int(interval)}M</Interval>\n"
        "        <StopAtDurationEnd>false</StopAtDurationEnd>\n"
        "      </Repetition>\n"
        "    </TimeTrigger>"
    )
    triggers_xml = "\n".join(triggers)
    working_dir = str(config.data_dir.resolve())

    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        "  <RegistrationInfo>\n"
        "    <Description>Continuum periodic local session sync and daily first-boot AI summary.</Description>\n"
        "  </RegistrationInfo>\n"
        "  <Triggers>\n"
        f"{triggers_xml}\n"
        "  </Triggers>\n"
        "  <Principals>\n"
        '    <Principal id="Author">\n'
        "      <LogonType>InteractiveToken</LogonType>\n"
        "      <RunLevel>LeastPrivilege</RunLevel>\n"
        "    </Principal>\n"
        "  </Principals>\n"
        "  <Settings>\n"
        "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n"
        "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n"
        "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n"
        "    <AllowHardTerminate>true</AllowHardTerminate>\n"
        "    <StartWhenAvailable>true</StartWhenAvailable>\n"
        "    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>\n"
        "    <IdleSettings>\n"
        "      <StopOnIdleEnd>false</StopOnIdleEnd>\n"
        "      <RestartOnIdle>false</RestartOnIdle>\n"
        "    </IdleSettings>\n"
        "    <AllowStartOnDemand>true</AllowStartOnDemand>\n"
        "    <Enabled>true</Enabled>\n"
        "    <Hidden>true</Hidden>\n"
        "    <RunOnlyIfIdle>false</RunOnlyIfIdle>\n"
        "    <WakeToRun>false</WakeToRun>\n"
        "    <ExecutionTimeLimit>PT30M</ExecutionTimeLimit>\n"
        "    <Priority>7</Priority>\n"
        "  </Settings>\n"
        "  <Actions Context=\"Author\">\n"
        "    <Exec>\n"
        f"      <Command>{xml_escape(str(exe))}</Command>\n"
        f"      <Arguments>{xml_escape(args_str)}</Arguments>\n"
        f"      <WorkingDirectory>{xml_escape(working_dir)}</WorkingDirectory>\n"
        "    </Exec>\n"
        "  </Actions>\n"
        "</Task>\n"
    )


def build_cron_line(config: SyncConfig, *, interval_minutes: int | None = None) -> str:
    interval = interval_minutes if interval_minutes is not None else config.schedule_interval_minutes
    exe = shlex.quote(str(Path(sys.executable).resolve()))
    args = " ".join(shlex.quote(a) for a in _sync_args(config, trigger="schedule"))
    expr = f"*/{interval} * * * *" if interval < 60 else f"0 */{max(1, interval // 60)} * * *"
    return f"{expr} {exe} {args} {CRON_MARKER}"


def build_launchd_plist(config: SyncConfig, *, interval_minutes: int | None = None, on_logon: bool | None = None) -> str:
    interval = interval_minutes if interval_minutes is not None else config.schedule_interval_minutes
    enable_logon = config.schedule_on_logon if on_logon is None else on_logon
    argv = [str(Path(sys.executable).resolve()), *_sync_args(config, trigger="schedule")]
    args_xml = "\n".join(f"    <string>{xml_escape(a)}</string>" for a in argv)
    run_at_load = "<true/>" if enable_logon else "<false/>"
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0">\n'
        "<dict>\n"
        "  <key>Label</key>\n"
        f"  <string>{MACOS_LABEL}</string>\n"
        "  <key>ProgramArguments</key>\n"
        "  <array>\n"
        f"{args_xml}\n"
        "  </array>\n"
        "  <key>StartInterval</key>\n"
        f"  <integer>{int(interval) * 60}</integer>\n"
        "  <key>RunAtLoad</key>\n"
        f"  {run_at_load}\n"
        "</dict>\n"
        "</plist>\n"
    )


def get_schedule_status(config: SyncConfig) -> ScheduleStatus:
    system = platform.system()
    exe = resolve_silent_python()
    cmd_preview = f"{exe} " + " ".join(_sync_args(config))

    if system == "Windows":
        proc = subprocess.run(
            ["schtasks", "/Query", "/TN", WINDOWS_TASK_NAME, "/V", "/FO", "LIST"],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            **_no_window_kwargs(),
        )
        if proc.returncode != 0:
            return ScheduleStatus(
                platform="Windows",
                installed=False,
                task_name=WINDOWS_TASK_NAME,
                interval_minutes=config.schedule_interval_minutes,
                on_logon=config.schedule_on_logon,
                command=cmd_preview,
                detail="尚未注册 Windows 计划任务",
            )
        next_run = last_run = last_result = None
        for line in proc.stdout.splitlines():
            if ":" not in line:
                continue
            k, _, v = line.partition(":")
            key = k.strip().casefold()
            val = v.strip()
            if key in {"next run time", "下次运行时间"}:
                next_run = val
            elif key in {"last run time", "上次运行时间"}:
                last_run = val
            elif key in {"last result", "上次结果"}:
                last_result = val
        return ScheduleStatus(
            platform="Windows",
            installed=True,
            task_name=WINDOWS_TASK_NAME,
            interval_minutes=config.schedule_interval_minutes,
            on_logon=config.schedule_on_logon,
            command=cmd_preview,
            detail="已注册 Windows Task Scheduler 定时任务",
            next_run=next_run,
            last_run=last_run,
            last_result=last_result,
        )

    if system == "Darwin":
        plist_path = Path.home() / "Library" / "LaunchAgents" / f"{MACOS_LABEL}.plist"
        installed = plist_path.is_file()
        return ScheduleStatus(
            platform="macOS",
            installed=installed,
            task_name=MACOS_LABEL,
            interval_minutes=config.schedule_interval_minutes,
            on_logon=config.schedule_on_logon,
            command=cmd_preview,
            detail=f"LaunchAgent: {plist_path}" if installed else "尚未安装 LaunchAgent",
        )

    proc = subprocess.run(["crontab", "-l"], capture_output=True, text=True, errors="replace", check=False)
    installed = proc.returncode == 0 and CRON_MARKER in proc.stdout
    return ScheduleStatus(
        platform=system or "POSIX",
        installed=installed,
        task_name="crontab",
        interval_minutes=config.schedule_interval_minutes,
        on_logon=config.schedule_on_logon,
        command=cmd_preview,
        detail="已注册用户 crontab" if installed else "尚未注册 crontab",
    )


def install_schedule(
    config: SyncConfig,
    *,
    interval_minutes: int | None = None,
    on_logon: bool | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    interval = interval_minutes if interval_minutes is not None else config.schedule_interval_minutes
    enable_logon = config.schedule_on_logon if on_logon is None else on_logon
    system = platform.system()

    if system == "Windows":
        xml_content = build_windows_task_xml(config, interval_minutes=interval, on_logon=enable_logon)
        if dry_run:
            return {
                "platform": "Windows",
                "task_name": WINDOWS_TASK_NAME,
                "interval_minutes": interval,
                "on_logon": enable_logon,
                "dry_run": True,
                "installed": False,
                "definition": xml_content,
            }
        config.data_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp_xml = tempfile.mkstemp(prefix="continuum-task-", suffix=".xml", dir=config.data_dir)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(xml_content.encode("utf-16"))
            proc = subprocess.run(
                ["schtasks", "/Create", "/TN", WINDOWS_TASK_NAME, "/XML", tmp_xml, "/F"],
                capture_output=True,
                text=True,
                errors="replace",
                check=False,
                **_no_window_kwargs(),
            )
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip()
                raise RuntimeError(f"注册 Windows 计划任务失败: {detail}")
        finally:
            try:
                os.remove(tmp_xml)
            except OSError:
                pass
        status = get_schedule_status(config)
        return {**status.to_dict(), "dry_run": False}

    if system == "Darwin":
        plist_content = build_launchd_plist(config, interval_minutes=interval, on_logon=enable_logon)
        plist_path = Path.home() / "Library" / "LaunchAgents" / f"{MACOS_LABEL}.plist"
        if dry_run:
            return {
                "platform": "macOS",
                "task_name": MACOS_LABEL,
                "interval_minutes": interval,
                "on_logon": enable_logon,
                "dry_run": True,
                "installed": False,
                "definition": plist_content,
            }
        plist_path.parent.mkdir(parents=True, exist_ok=True)
        plist_path.write_text(plist_content, encoding="utf-8")
        subprocess.run(["launchctl", "unload", str(plist_path)], capture_output=True, check=False)
        proc = subprocess.run(["launchctl", "load", str(plist_path)], capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"加载 macOS LaunchAgent 失败: {(proc.stderr or proc.stdout).strip()}")
        return {**get_schedule_status(config).to_dict(), "dry_run": False}

    cron_line = build_cron_line(config, interval_minutes=interval)
    if dry_run:
        return {
            "platform": system or "POSIX",
            "task_name": "crontab",
            "interval_minutes": interval,
            "on_logon": enable_logon,
            "dry_run": True,
            "installed": False,
            "definition": cron_line,
        }
    current = subprocess.run(["crontab", "-l"], capture_output=True, text=True, check=False)
    existing_lines = [line for line in (current.stdout if current.returncode == 0 else "").splitlines() if CRON_MARKER not in line]
    existing_lines.append(cron_line)
    if enable_logon:
        exe = shlex.quote(str(Path(sys.executable).resolve()))
        args = " ".join(shlex.quote(a) for a in _sync_args(config, trigger="logon"))
        existing_lines.append(f"@reboot sleep 60 && {exe} {args} {CRON_MARKER}")
    payload = "\n".join(existing_lines).strip() + "\n"
    proc = subprocess.run(["crontab", "-"], input=payload, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"更新 crontab 失败: {(proc.stderr or proc.stdout).strip()}")
    return {**get_schedule_status(config).to_dict(), "dry_run": False}


def uninstall_schedule(config: SyncConfig) -> dict[str, Any]:
    system = platform.system()
    if system == "Windows":
        proc = subprocess.run(
            ["schtasks", "/Delete", "/TN", WINDOWS_TASK_NAME, "/F"],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            **_no_window_kwargs(),
        )
        return {
            "platform": "Windows",
            "task_name": WINDOWS_TASK_NAME,
            "removed": proc.returncode == 0,
            "detail": (proc.stdout or proc.stderr or "").strip(),
        }
    if system == "Darwin":
        plist_path = Path.home() / "Library" / "LaunchAgents" / f"{MACOS_LABEL}.plist"
        removed = False
        if plist_path.is_file():
            subprocess.run(["launchctl", "unload", str(plist_path)], capture_output=True, check=False)
            plist_path.unlink(missing_ok=True)
            removed = True
        return {"platform": "macOS", "task_name": MACOS_LABEL, "removed": removed}

    current = subprocess.run(["crontab", "-l"], capture_output=True, text=True, check=False)
    if current.returncode != 0:
        return {"platform": system or "POSIX", "task_name": "crontab", "removed": False}
    kept = [line for line in current.stdout.splitlines() if CRON_MARKER not in line]
    removed = len(kept) != len(current.stdout.splitlines())
    if removed:
        subprocess.run(["crontab", "-"], input=("\n".join(kept).strip() + "\n" if kept else ""), text=True, check=False)
    return {"platform": system or "POSIX", "task_name": "crontab", "removed": removed}


def run_schedule_now(config: SyncConfig) -> dict[str, Any]:
    system = platform.system()
    if system == "Windows":
        proc = subprocess.run(
            ["schtasks", "/Run", "/TN", WINDOWS_TASK_NAME],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            **_no_window_kwargs(),
        )
        if proc.returncode != 0:
            raise RuntimeError(f"触发 Windows 计划任务失败: {(proc.stderr or proc.stdout).strip()}")
        return {"platform": "Windows", "task_name": WINDOWS_TASK_NAME, "triggered": True, "detail": proc.stdout.strip()}
    raise RuntimeError(f"当前平台 {system} 请直接运行 `ctm sync` 触发同步。")
