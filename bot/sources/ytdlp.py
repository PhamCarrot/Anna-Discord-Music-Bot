import asyncio
import json
import logging
import sys
from contextlib import suppress

from bot.models import ErrorReason, SourceError

log = logging.getLogger(__name__)


def _classify_stderr(stderr: str) -> ErrorReason:
    text = stderr.lower()
    if "sign in" in text and "not a bot" in text:
        return ErrorReason.UNAUTHORIZED
    if "geo restriction" in text or "not available in your country" in text:
        return ErrorReason.RESTRICTED
    if "404" in text or "not found" in text or "this video is unavailable" in text:
        return ErrorReason.NOT_FOUND
    if any(marker in text for marker in ("403", "forbidden", "private", "sign in", "age-restricted")):
        return ErrorReason.RESTRICTED
    if "429" in text or "too many requests" in text:
        return ErrorReason.QUOTA
    if "timed out" in text or "timeout" in text:
        return ErrorReason.TIMEOUT
    return ErrorReason.NETWORK


class YtDlpClient:
    source_name: str
    options: tuple[str, ...] = ()

    def __init__(
        self,
        timeout: float = 25.0,
        concurrency: int = 2,
        python_executable: str | None = None,
    ):
        self.timeout = timeout
        self.python_executable = python_executable or sys.executable
        self._semaphore = asyncio.Semaphore(concurrency)

    async def close(self) -> None:
        return None

    async def _run_extractor(self, args: list[str]) -> str:
        command = [
            self.python_executable, "-m", "yt_dlp", "--ignore-config", "--encoding", "utf-8", *self.options, *args
        ]
        async with self._semaphore:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=self.timeout)
            except (TimeoutError, asyncio.CancelledError) as exc:
                with suppress(ProcessLookupError):
                    process.kill()
                try:
                    await asyncio.wait_for(process.wait(), timeout=5)
                except TimeoutError:
                    log.warning("yt-dlp did not exit after it was killed")
                if isinstance(exc, TimeoutError):
                    raise SourceError(ErrorReason.TIMEOUT, f"{self.source_name} extraction timed out") from exc
                raise
        if process.returncode != 0:
            stderr_text = stderr.decode("utf-8", errors="replace")[-500:]
            last_line = stderr_text.splitlines()[-1] if stderr_text else ""
            reason = _classify_stderr(last_line)
            if reason is ErrorReason.NETWORK:
                reason = _classify_stderr(stderr_text)
            log.info("yt-dlp exited with code %s: %s", process.returncode, last_line[:160])
            raise SourceError(reason, f"{self.source_name} extraction failed ({reason.value})")
        return stdout.decode("utf-8", errors="replace")

    async def _extract_json(self, args: list[str]) -> dict:
        raw = await self._run_extractor(args)
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise SourceError(ErrorReason.NETWORK, f"{self.source_name} returned unreadable JSON") from exc
        if not isinstance(payload, dict):
            raise SourceError(ErrorReason.NETWORK, f"{self.source_name} returned an unexpected JSON type")
        return payload
