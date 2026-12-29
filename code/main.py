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
import getpass
import sys
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from code.web.web_interface import run_server  # noqa: E402
from code.core.auth import hash_password  # noqa: E402
from code.core.logging_utils import configure_logging, get_logger  # noqa: E402
from code.models.llm_adapter import load_env_file  # noqa: E402


def _log_timezone() -> None:
    """启动时把时区打进日志：提醒/日历都按本地时间算，时区错了能一眼看出来。"""
    logger = get_logger("main")
    now = datetime.now().astimezone()
    offset = now.strftime("%z")
    logger.info(
        "本地时区：%s（UTC%s），当前时间 %s",
        now.tzname() or "未知",
        f"{offset[:3]}:{offset[3:]}" if offset else "?",
        now.strftime("%Y-%m-%d %H:%M:%S"),
    )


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
    parser.add_argument(
        "--hash-password",
        action="store_true",
        help="交互式生成登录密码哈希（用于 AIFRIEND_PASSWORD_HASH）后退出",
    )
    return parser


def _hash_password_interactive() -> int:
    """交互式生成密码哈希；不接收命令行密码参数，避免密码留在 shell 历史里。"""
    try:
        password = getpass.getpass("请输入登录密码（输入时不显示）：")
        confirm = getpass.getpass("请再次输入登录密码：")
    except (EOFError, KeyboardInterrupt):
        print("\n已取消", file=sys.stderr)
        return 1
    if not password:
        print("密码不能为空", file=sys.stderr)
        return 2
    if password != confirm:
        print("两次输入的密码不一致", file=sys.stderr)
        return 2
    encoded = hash_password(password)
    # stdout 只输出可直接追加到 .env 的一行，提示写到 stderr。
    print(f"AIFRIEND_PASSWORD_HASH='{encoded}'")
    print("# 请把上面这行保存到部署环境的 .env 或环境变量中；不要保存明文密码。", file=sys.stderr)
    return 0


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.hash_password:
        return _hash_password_interactive()
    load_env_file(include_auth=True)
    configure_logging()
    _log_timezone()
    run_server(
        host=args.host,
        port=args.port,
        open_browser=args.open_browser,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
