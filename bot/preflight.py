import asyncio
import importlib
import importlib.metadata
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import discord
import discord.opus

from bot.config import Config


@dataclass(frozen=True)
class PreflightItem:
    name: str
    ok: bool
    detail: str


@dataclass(frozen=True)
class PreflightReport:
    items: list[PreflightItem] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(item.ok for item in self.items)


async def _run_command(*args: str) -> tuple[int, str]:
    try:
        process = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        output, _ = await asyncio.wait_for(process.communicate(), timeout=10)
        return process.returncode or 0, output.decode("utf-8", errors="replace")
    except (OSError, TimeoutError) as exc:
        return 1, f"{type(exc).__name__}: {exc}"


def _package_version(name: str) -> str:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return "not installed"


async def run_preflight(config: Config) -> PreflightReport:
    items: list[PreflightItem] = []
    python_ok = sys.version_info >= (3, 11)
    items.append(PreflightItem("python", python_ok, sys.version.split()[0]))
    items.append(PreflightItem("discord.py", True, discord.__version__))
    davey_version = _package_version("davey")
    items.append(PreflightItem("davey", davey_version != "not installed", davey_version))
    try:
        importlib.import_module("nacl.secret")
    except ImportError:
        items.append(PreflightItem("PyNaCl", False, "Install the voice dependencies from requirements.txt"))
    else:
        items.append(PreflightItem("PyNaCl", True, _package_version("PyNaCl")))
    try:
        discord.opus.Encoder()
        items.append(PreflightItem("libopus", True, "Opus encoder is ready"))
    except Exception as exc:
        items.append(PreflightItem("libopus", False, f"Could not initialize the Opus encoder: {type(exc).__name__}"))
    code, version_output = await _run_command(config.ffmpeg_executable, "-version")
    first_line = version_output.splitlines()[0] if version_output.splitlines() else "no output"
    items.append(PreflightItem("ffmpeg", code == 0, first_line))
    if code == 0:
        _code, protocols = await _run_command(config.ffmpeg_executable, "-hide_banner", "-protocols")
        _code, demuxers = await _run_command(config.ffmpeg_executable, "-hide_banner", "-demuxers")
        _code, decoders = await _run_command(config.ffmpeg_executable, "-hide_banner", "-decoders")
        has_https = "https" in protocols
        has_hls = "hls" in demuxers.lower()
        has_aac = "aac" in decoders.lower()
        items.append(PreflightItem("ffmpeg-https", has_https, "protocol https"))
        items.append(PreflightItem("ffmpeg-hls", has_hls, "HLS demuxer or protocol"))
        items.append(PreflightItem("ffmpeg-aac", has_aac, "decoder aac"))
    try:
        config.data_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=config.data_dir, delete=True) as handle:
            handle.write(b"preflight")
        items.append(PreflightItem("data-dir", True, str(Path(config.data_dir))))
    except OSError as exc:
        items.append(PreflightItem("data-dir", False, f"Directory is not writable: {type(exc).__name__}"))
    code, ytdlp_version = await _run_command(sys.executable, "-m", "yt_dlp", "--version")
    version_text = ytdlp_version.splitlines()[0].strip() if ytdlp_version.splitlines() else "no output"
    items.append(PreflightItem("yt-dlp", code == 0 and bool(version_text), version_text))
    return PreflightReport(items)


def format_preflight(report: PreflightReport) -> str:
    lines = []
    for item in report.items:
        status = "OK" if item.ok else "FAIL"
        lines.append(f"{status} {item.name}: {item.detail}")
    return "\n".join(lines)
