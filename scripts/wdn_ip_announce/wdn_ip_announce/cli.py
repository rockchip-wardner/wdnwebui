"""Command line entrypoints: run the daemon or request a manual replay."""

from __future__ import annotations

import argparse
import json
import logging
import socket
import sys
from pathlib import Path

from .config import Config, load_config
from .daemon import AnnouncerDaemon

DEFAULT_CONFIG = "/etc/wdn-ip-announce.json"


def _replay(config: Config) -> int:
    path = Path(config.control_socket)
    if not path.exists():
        print(f"播报服务未运行：找不到控制 socket {path}", file=sys.stderr)
        return 1
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        sock.sendto(b"replay", str(path))
    except OSError as exc:
        print(f"无法请求重播：{exc}", file=sys.stderr)
        return 1
    finally:
        sock.close()
    print("已请求播报当前网络地址")
    return 0


def _run(config: Config) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        return AnnouncerDaemon(config).run()
    except Exception as exc:
        logging.getLogger("wdn-ip-announce").exception("服务启动失败: %s", exc)
        return 1


def main(argv: list[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    commands = {"run", "replay"}
    if not args_list or args_list[0] not in commands | {"-h", "--help"}:
        args_list.insert(0, "replay")

    parser = argparse.ArgumentParser(
        prog="wdn-ip-announce",
        description="开机播报板子有线/无线局域网 IPv4 地址",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    replay_parser = subparsers.add_parser("replay", help="立即重播当前地址")
    replay_parser.add_argument("--config", default=DEFAULT_CONFIG)

    run_parser = subparsers.add_parser("run", help="运行常驻播报服务")
    run_parser.add_argument("--config", default=DEFAULT_CONFIG)

    args = parser.parse_args(args_list)
    config_path = args.config if Path(args.config).exists() else None
    try:
        config = load_config(config_path)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"配置无效：{exc}", file=sys.stderr)
        return 2

    if args.command == "replay":
        return _replay(config)
    return _run(config)
