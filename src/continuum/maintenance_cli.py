"""Continuum 数据维护命令行入口。"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

from .maintenance import (
    MaintenanceError,
    create_backup,
    delete_data,
    measure_data,
    migrate_data,
    restore_backup,
    verify_maintenance_flow,
)


def _data_dir() -> Path:
    return Path(os.environ.get("CONTINUUM_DATA_DIR") or Path.home() / ".continuum")


def _backup_root(data_dir: Path) -> Path:
    configured = os.environ.get("CONTINUUM_BACKUP_DIR")
    return Path(configured) if configured else data_dir.parent / f"{data_dir.name}-backups"


def add_maintenance_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    maintenance = subparsers.add_parser("maintenance", help="执行数据备份、恢复、迁移、删除和测量。")
    commands = maintenance.add_subparsers(dest="maintenance_command", required=True)

    backup = commands.add_parser("backup", help="创建带清单和 SHA-256 校验的备份。")
    backup.add_argument("--data-dir", type=Path, default=_data_dir())
    backup.add_argument("--backup-root", type=Path)
    backup.add_argument("--generated-dir", type=Path)
    backup.add_argument("--keep", type=int, default=5)
    backup.add_argument("--retention-days", type=int)
    backup.add_argument("--created-at")
    backup.add_argument("--json", action="store_true")

    restore = commands.add_parser("restore", help="校验备份并恢复数据层。")
    restore.add_argument("--backup-dir", type=Path, required=True)
    restore.add_argument("--data-dir", type=Path, default=_data_dir())
    restore.add_argument("--generated-dir", type=Path)
    restore.add_argument("--replace", action="store_true", help="替换已有目标目录。")
    restore.add_argument("--json", action="store_true")

    migrate = commands.add_parser("migrate", help="执行所有已有数据层的向前兼容迁移。")
    migrate.add_argument("--data-dir", type=Path, default=_data_dir())
    migrate.add_argument("--json", action="store_true")

    delete = commands.add_parser("delete", help="删除数据层和生成视图。")
    delete.add_argument("--data-dir", type=Path, default=_data_dir())
    delete.add_argument("--generated-dir", type=Path)
    delete.add_argument("--confirm", dest="confirmation", required=True, help="必须明确输入 DELETE。")
    delete.add_argument("--json", action="store_true")

    measure = commands.add_parser("measure", help="输出存储、覆盖、接续、Token 和成本测量结果。")
    measure.add_argument("--data-dir", type=Path, default=_data_dir())
    measure.add_argument("--generated-dir", type=Path)
    measure.add_argument("--json", action="store_true")

    verify = commands.add_parser("verify", help="运行合成数据维护验收流程。")
    verify.add_argument("--json", action="store_true")
    return maintenance


def run_maintenance_command(arguments: argparse.Namespace) -> int:
    data_dir = arguments.data_dir if hasattr(arguments, "data_dir") else None
    generated = arguments.generated_dir if hasattr(arguments, "generated_dir") else None
    try:
        if arguments.maintenance_command == "backup":
            data_dir = data_dir or _data_dir()
            result = create_backup(
                data_dir,
                arguments.backup_root or _backup_root(data_dir),
                generated_dir=generated,
                keep=arguments.keep,
                created_at=arguments.created_at,
                retention_days=arguments.retention_days,
            ).to_dict()
        elif arguments.maintenance_command == "restore":
            result = restore_backup(
                arguments.backup_dir,
                data_dir or _data_dir(),
                generated_dir=generated,
                replace=arguments.replace,
            )
        elif arguments.maintenance_command == "migrate":
            result = migrate_data(data_dir or _data_dir())
        elif arguments.maintenance_command == "delete":
            result = delete_data(
                data_dir or _data_dir(),
                generated_dir=generated,
                confirmation=arguments.confirmation,
            )
        elif arguments.maintenance_command == "measure":
            result = measure_data(data_dir or _data_dir(), generated_dir=generated)
        else:
            result = verify_maintenance_flow()
    except (MaintenanceError, OSError, ValueError, RuntimeError, sqlite3.Error) as error:
        print(f"错误: {error}", file=sys.stderr)
        return 2

    if arguments.json:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    elif arguments.maintenance_command == "verify":
        print("维护流程验证通过" if result["passed"] else "维护流程验证失败")
        for name, check in result["checks"].items():
            print(f"{'通过' if check['passed'] else '失败'}\t{name}")
    elif arguments.maintenance_command == "backup":
        print(f"备份已创建：{result['backup_dir']}，文件 {result['files']}，字节 {result['bytes']}")
    elif arguments.maintenance_command == "restore":
        print(f"备份已恢复：{result['data_dir']}，文件 {result['files']}")
    elif arguments.maintenance_command == "delete":
        print(f"数据已删除：{len(result['removed'])} 个目标，校验 {'通过' if result['verified_empty'] else '失败'}")
    else:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result.get("passed", True) else 1
