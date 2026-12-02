import argparse
import asyncio
import sys
from contextlib import suppress

from bot.config import load_config
from bot.logging_config import configure_logging
from bot.preflight import format_preflight, run_preflight


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="discord-music-bot")
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--preflight", action="store_true")
    return parser


def prepare_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        with suppress(AttributeError, OSError):
            stream.reconfigure(encoding="utf-8", errors="replace")


async def preflight(config) -> int:
    report = await run_preflight(config)
    print(format_preflight(report))
    return 0 if report.ok else 1


def main() -> int:
    prepare_console()
    args = build_parser().parse_args()
    config = load_config(args.env_file, require_token=not args.preflight)
    configure_logging(config.log_level)
    if args.preflight:
        return asyncio.run(preflight(config))
    from bot.discord_ui.client import MusicBot

    bot = MusicBot(config)
    bot.run(config.discord_token, log_handler=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
