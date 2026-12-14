"""Give closed capture segments their final form.

``x.rec.ts`` becomes ``x.mp4`` (a lossless remux; the TS is then deleted unless
the user keeps it) or simply ``x.ts``. The source file is only ever removed
after its replacement is complete, and a segment that cannot be remuxed is kept
as ``x.ts`` rather than retried forever.
"""

from __future__ import annotations

import asyncio
import glob
import logging
import os
import shutil
from collections.abc import Callable
from pathlib import Path

from .config import Config
from .models import Settings
from .recorder import PARTIAL

log = logging.getLogger(__name__)

RESERVE = 200 * 2**20  # free bytes to leave untouched when remuxing


class Postprocessor:
    def __init__(self, config: Config, settings: Callable[[], Settings], changed: Callable[[], None]) -> None:
        self._config = config
        self._settings = settings
        self._changed = changed  # called whenever the set of finished files changes
        self._queue: asyncio.Queue[Path] = asyncio.Queue()
        self._task: asyncio.Task | None = None
        self._busy = False

    def submit(self, path: Path) -> None:
        self._queue.put_nowait(path)

    @property
    def pending(self) -> int:
        return self._queue.qsize() + self._busy

    async def start(self) -> None:
        """Pick up what a previous run left behind, then start working."""
        orphans = await asyncio.to_thread(self._recover)
        if orphans:
            log.info("recovering %d unfinished recording(s) from the last run", len(orphans))
        for path in orphans:
            self.submit(path)
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def drain(self) -> None:
        """Wait until every submitted segment has been handled."""
        await self._queue.join()

    def _recover(self) -> list[Path]:
        orphans = sorted(self._config.download_dir.rglob(f"*{PARTIAL}"))
        for orphan in orphans:
            # A remux that was cut short left its half-written output next to its source.
            # Only those are ours to remove: the folder may hold other programs' files too.
            stem = glob.escape(orphan.name.removesuffix(PARTIAL))
            for stale in orphan.parent.glob(f"{stem}*.mp4.part"):
                stale.unlink(missing_ok=True)
        return orphans

    async def _run(self) -> None:
        while True:
            path = await self._queue.get()
            self._busy = True
            try:
                await self._finish(path)
            except Exception:
                log.exception("could not finish %s", path.name)
            finally:
                self._busy = False
                self._queue.task_done()
            self._changed()

    async def _finish(self, path: Path) -> None:
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            return
        if size == 0:
            path.unlink(missing_ok=True)
            return
        settings = self._settings()
        stem = path.name.removesuffix(PARTIAL)
        if settings.output_format == "mp4" and await self._remux(path, size, _vacant(path.with_name(f"{stem}.mp4"))):
            if not settings.keep_ts:
                path.unlink()
                return
        path.rename(_vacant(path.with_name(f"{stem}.ts")))

    async def _remux(self, source: Path, size: int, target: Path) -> bool:
        if shutil.disk_usage(source.parent).free < size + RESERVE:
            log.warning("not enough free space to convert %s, keeping it as TS", source.name)
            return False
        part = target.with_name(f"{target.name}.part")
        command = [
            self._config.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
            "-i", str(source), "-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy",
        ]  # fmt: skip
        if await self._video_codec(source) == "hevc":
            command += ["-tag:v", "hvc1"]  # the tag Apple players insist on
        command += ["-movflags", "+faststart", "-f", "mp4", str(part)]
        try:
            code, output = await _run(command, timeout=600 + size / 1e6)
            if code == 0 and part.stat().st_size > 0:
                # Keep the capture's own clock: the file's mtime is when the recording stopped.
                recorded = source.stat()
                os.utime(part, (recorded.st_atime, recorded.st_mtime))
                os.replace(part, target)
                return True
            reason = (output.splitlines() or [f"exit {code}"])[-1][-200:]
            log.warning("could not convert %s, keeping it as TS: %s", source.name, reason)
            return False
        finally:
            part.unlink(missing_ok=True)

    async def _video_codec(self, source: Path) -> str:
        command = [
            self._config.ffprobe, "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=codec_name", "-of", "default=nw=1:nk=1", str(source),
        ]  # fmt: skip
        try:
            code, output = await _run(command, timeout=60)
        except OSError:
            return ""
        # A TS lists its streams once per programme, hence possibly several lines.
        return (output.split() or [""])[0] if code == 0 else ""


def _vacant(path: Path) -> Path:
    """``path``, or a numbered sibling if that name is taken."""
    candidate, number = path, 1
    while candidate.exists():
        number += 1
        candidate = path.with_name(f"{path.stem}_{number}{path.suffix}")
    return candidate


async def _run(command: list[str], timeout: float) -> tuple[int, str]:
    """Run a command to completion; it is killed if we are cancelled or it overruns."""
    process = await asyncio.create_subprocess_exec(
        *command, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(), timeout)
    except asyncio.TimeoutError:
        return -1, "timed out"
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    return process.returncode or 0, output.decode("utf-8", "replace").strip()
