from __future__ import annotations

import argparse
import asyncio
import logging
import sys

import fusion_channel
from fusion_channel.config import ConfigError
from fusion_channel.registry import ChannelRegistry
from fusion_channel.storage import MemoryStore

logger = logging.getLogger(__name__)


def _build_registry(config_path: str) -> ChannelRegistry:
    # Lightweight registry for CLI use: MemoryStore is fine — no inbound
    # archive/outbox persistence expected from a shell check.
    return ChannelRegistry.from_config(config_path, store=MemoryStore())


def cmd_check_config(args: argparse.Namespace) -> int:
    try:
        registry = _build_registry(args.config)
    except ConfigError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    print(f"OK: {len(registry.channels)} channel(s)")
    for channel_id, adapter in registry.adapters.items():
        print(f"  {channel_id}: adapter={adapter.adapter_id()}")
    return 0


async def _test_connection(config_path: str, channel_id: str) -> int:
    try:
        registry = _build_registry(config_path)
    except ConfigError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    if channel_id not in registry.adapters:
        print(f"FAIL: unknown channel {channel_id} (have: {', '.join(registry.adapters)})", file=sys.stderr)
        return 1
    result = await registry.test_connection(channel_id)
    print(f"{'OK' if result.ok else 'FAIL'}: {result.detail}")
    return 0 if result.ok else 1


def cmd_test_connection(args: argparse.Namespace) -> int:
    return asyncio.run(_test_connection(args.config, args.channel_id))


def cmd_version(_args: argparse.Namespace) -> int:
    print(f"fusion-channel {fusion_channel.__version__}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fusion-channel", description="fusion-channel diagnostics CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("version", help="print version").set_defaults(func=cmd_version)

    p_check = sub.add_parser("check-config", help="validate a channels config (PRD 4.3 YAML) and exit")
    p_check.add_argument("config", help="path to channels.yaml")
    p_check.set_defaults(func=cmd_check_config)

    p_test = sub.add_parser("test-connection", help="run a channel adapter's test_connection")
    p_test.add_argument("config", help="path to channels.yaml")
    p_test.add_argument("channel_id", help="channel id from the config")
    p_test.set_defaults(func=cmd_test_connection)

    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
