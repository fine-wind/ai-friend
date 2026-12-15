#!/usr/bin/env python3
"""AI 朋友 - 启动入口

用法（在项目根目录执行）：
    python code/main.py
    python code/main.py --port 8080
    python code/main.py --host 0.0.0.0 --open

也可以使用模块方式启动：
    python -m code.main

LLM 后端、模型和密钥请在启动后的网页「设置」中配置，无需启动参数。
"""

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from code.web.web_interface import run_server  # noqa: E402


def _port(value: str) -> int:
    try:
        port = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"端口必须是整数：{value}")
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError(f"端口超出范围（1-65535）：{port}")
    return port


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="启动 AI 朋友 Web 服务（LLM 配置在网页设置页完成）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（局域网访问用 0.0.0.0）")
    parser.add_argument("--port", type=_port, default=5000, help="监听端口")
    parser.add_argument("--open", dest="open_browser", action="store_true", help="启动后自动打开浏览器")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    run_server(
        host=args.host,
        port=args.port,
        open_browser=args.open_browser,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
