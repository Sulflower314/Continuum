"""Continuum 命令行入口。"""

from __future__ import annotations

import argparse
from typing import Sequence

from . import __version__


def build_parser() -> argparse.ArgumentParser:
    """创建基础命令行解析器。"""
    parser = argparse.ArgumentParser(
        prog="ctm",
        description="Continuum，连接跨 AI 工作连续性与个人时间线连续性。",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
        help="显示版本并退出。",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """解析命令行参数并返回进程退出码。"""
    build_parser().parse_args(argv)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
