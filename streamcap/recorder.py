"""Capture one live broadcast with ffmpeg and keep it going through drops.

ffmpeg copies the stream into MPEG-TS segments named
``<handle>_<local time>.rec.ts``. TS stays playable when it is cut off at any
byte, so a crash costs a second of video at most. A segment keeps the
``.rec.ts`` suffix until the postprocessor has given it its final form;
whatever still carries the suffix at startup is an orphan to recover.

ffmpeg is never asked to reconnect on its own. When it exits or stops
producing data we ask the source whether the broadcast is still on, and start
a fresh ffmpeg within seconds if it is. That is what keeps one broadcast from
turning into a dozen files with minutes missing in between.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shutil
import signal
import threading
import time
from asyncio.subprocess import DEVNULL, PIPE
from collections import deque
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from pathlib import Path

from .config import Config
from .errors import NotFound, SourceError
from .models import Channel, LiveStatus, Settings
from .selection import Pick, rank
from .sources.base import LiveSource

log = logging.getLogger(__name__)

PARTIAL = ".rec.ts"
_QUERY = re.compile(r"\?\S+")  # signed stream URLs do not belong in logs


@dataclass(frozen=True)
class Timing:
    tick: float = 5.0  # seconds between health checks of a running capture
    stall: float = 30.0  # no new bytes for this long: the connection is dead
    stop_grace: float = 8.0  # how long ffmpeg gets to exit after SIGINT
    healthy: float = 30.0  # a capture that lasted this long resets the backoff
    settle: float = 60.0  # how long to insist on the rendition that was working before taking another
    give_up: float = 600.0  # nothing captured for this long: end the session
    retry: tuple[float, ...] = (1, 2, 5, 10, 20, 30)
    spacing: float = 1.0  # segment names carry whole seconds; keep captures apart


@dataclass
class Session:
    """One broadcast being recorded, as the UI shows it."""

    started_at: int
    room_id: str = ""
    title: str = ""
    quality: str = ""
    codec: str = ""
    width: int = 0  # as advertised by the source, until measured from what is being written
    height: int = 0
    size: int = 0  # bytes written so far
    files: int = 0
    reconnects: int = 0
    connected: bool = False  # False while (re)connecting


@dataclass(frozen=True)
class _Capture:
    reason: str  # "exited", "stalled" or "disk_full"
    seconds: float
    wrote: bool


class Recorder:
    def __init__(
        self,
        config: Config,
        settings: Callable[[], Settings],
        finished: Callable[[Path], None],
        timing: Timing = Timing(),
    ) -> None:
        self._config = config
        self._settings = settings
        self._finished = finished  # receives every closed segment
        self._timing = timing

    def disk_low(self) -> bool:
        try:
            free = shutil.disk_usage(self._config.download_dir).free
        except OSError:
            return False
        return free < self._settings().min_free_gb * 2**30

    async def record(
        self,
        source: LiveSource,
        channel: Channel,
        status: LiveStatus,
        credential: Callable[[], str],
        publish: Callable[[Session], None],
    ) -> str:
        """Record ``channel`` until its broadcast is over.

        Returns why it stopped: ``"ended"``, ``"disk_full"`` or ``"lost"`` (the
        source still says live, but nothing could be captured for a long time).
        """
        timing = self._timing
        session = Session(started_at=int(time.time()))
        directory = self._config.download_dir / source.name / channel.handle
        directory.mkdir(parents=True, exist_ok=True)
        misses = 0  # consecutive captures that did not last
        turn = 0  # which of the candidate URLs is next; a capture that fails moves on
        proven = None  # the rendition this session last got data from
        insisting = False
        last_data = time.monotonic()

        while True:
            settings = self._settings()
            picks = rank(status.variants, codec=settings.codec, max_resolution=settings.max_resolution)
            if not picks:
                return "ended"
            # When the best rendition was working and then stops, so does every other one as a
            # rule: the streamer's connection hiccuped. Stay with it for a while, or the rest of
            # the broadcast ends up in whatever lower quality happened to answer first.
            best = _rendition(picks[0])
            insist = proven == best and time.monotonic() - last_data < timing.settle
            if insist != insisting:
                insisting, turn = insist, 0
            if insisting:
                picks = [pick for pick in picks if _rendition(pick) == best]
            pick = picks[turn % len(picks)]
            session.room_id, session.title = status.room_id, status.title
            if (session.quality, session.codec) != _rendition(pick) or not session.height:
                session.width, session.height = pick.variant.width, pick.variant.height  # until measured
            session.quality, session.codec = _rendition(pick)
            publish(session)

            capture = await self._capture(pick.url, source, directory, channel.handle, session, publish)
            stopped = time.monotonic()
            session.connected = False
            publish(session)
            if capture.reason == "disk_full":
                return "disk_full"
            if capture.wrote:
                last_data, proven = stopped, _rendition(pick)
            healthy = capture.wrote and capture.seconds >= timing.healthy
            misses, turn = (0, 0) if healthy else (misses + 1, turn + 1)
            if misses:
                await asyncio.sleep(timing.retry[min(misses, len(timing.retry)) - 1])

            try:
                status = await source.status(channel.handle, credential())
            except NotFound:
                return "ended"
            except SourceError as exc:
                # The source is unreachable, which says nothing about the
                # broadcast. Stream URLs stay valid for days: try them again.
                log.info("%s: cannot refresh status (%s), retrying with the same streams", channel.handle, exc)
            if not status.recordable:
                return "ended"
            if time.monotonic() - last_data > timing.give_up:
                return "lost"
            session.reconnects += 1
            await asyncio.sleep(max(0.0, timing.spacing - (time.monotonic() - stopped)))

    async def _capture(
        self,
        url: str,
        source: LiveSource,
        directory: Path,
        handle: str,
        session: Session,
        publish: Callable[[Session], None],
    ) -> _Capture:
        """Run one ffmpeg until it exits, stalls or has to be stopped."""
        timing = self._timing
        segments = await asyncio.to_thread(_Segments, directory, f"{handle}_")
        size_before, files_before = session.size, session.files
        process = await asyncio.create_subprocess_exec(
            *self._command(url, source, segments.pattern), stdin=DEVNULL, stdout=DEVNULL, stderr=PIPE
        )
        tail: deque[str] = deque(maxlen=12)
        drain = asyncio.create_task(_drain(process.stderr, tail))
        measure = asyncio.create_task(self._measure(segments, session, publish))
        started = last_growth = time.monotonic()
        written = 0
        reason = "exited"

        async def sweep(final: bool) -> None:
            nonlocal written, last_growth
            total, files, closed = await asyncio.to_thread(segments.sweep, final)
            if total > written:
                written, last_growth = total, time.monotonic()
                session.connected = not final
            session.size, session.files = size_before + written, files_before + files
            for path in closed:
                self._finished(path)

        try:
            while True:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(process.wait(), timing.tick)
                    break
                await sweep(final=False)
                publish(session)
                if time.monotonic() - last_growth > timing.stall:
                    reason = "stalled"
                    break
                if self.disk_low():
                    reason = "disk_full"
                    break
        finally:

            async def close() -> None:
                measure.cancel()
                await self._stop(process)
                await asyncio.gather(measure, return_exceptions=True)
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(drain, 2)
                await sweep(final=True)

            # Pausing, removing or shutting down may cancel us at any moment, also right here.
            # The last segment still has to be handed over, so this part always runs to its end.
            await _complete(close())

        seconds = time.monotonic() - started
        if reason != "exited" or process.returncode or not written:
            log.info(
                "%s: capture %s after %.0fs (ffmpeg exit %s, %d bytes)%s",
                handle, reason, seconds, process.returncode, written, f": {' | '.join(tail)}" if tail else "",
            )  # fmt: skip
        return _Capture(reason, seconds, written > 0)

    async def _measure(self, segments: _Segments, session: Session, publish: Callable[[Session], None]) -> None:
        """Show the picture size really being written: sources advertise a nominal one."""
        probes = 0
        while probes < 6:
            await asyncio.sleep(self._timing.tick)
            if segments.newest is None:
                continue  # ffmpeg has not written anything yet
            probes += 1
            size = await _picture_size(self._config.ffprobe, segments.newest)
            if size:
                session.width, session.height = size
                publish(session)
                return

    def _command(self, url: str, source: LiveSource, pattern: str) -> list[str]:
        settings = self._settings()
        # 0 means "do not split": one file per capture, however long it runs.
        segment_seconds = settings.segment_minutes * 60 or 30 * 24 * 3600
        command = [
            self._config.ffmpeg, "-hide_banner", "-nostdin", "-nostats", "-loglevel", "error",
            "-rw_timeout", "15000000",
            "-user_agent", source.stream_user_agent(),
        ]  # fmt: skip
        if settings.proxy:
            command += ["-http_proxy", settings.proxy]
        command += [
            "-fflags", "+discardcorrupt",
            "-i", url,
            "-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy",
            # Without this the segment muxer sits on up to 256 KB before writing: seconds of
            # video lost in a crash, and a quiet stream would look stalled to the watchdog.
            "-fflags", "+flush_packets",
            "-f", "segment", "-segment_format", "mpegts", "-segment_time", str(segment_seconds),
            "-reset_timestamps", "1", "-strftime", "1",
            pattern,
        ]  # fmt: skip
        return command

    async def _stop(self, process: asyncio.subprocess.Process) -> None:
        # ffmpeg closes its output cleanly on SIGINT. While it is blocked reading a dead
        # connection it only notices the second one, hence the nudge after a second.
        grace = self._timing.stop_grace
        for patience in (min(1.0, grace), grace):
            if process.returncode is not None:
                return
            with contextlib.suppress(ProcessLookupError):
                process.send_signal(signal.SIGINT)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(process.wait(), patience)
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()


class _Segments:
    """The files one ffmpeg run produces. Blocking; call from a worker thread."""

    def __init__(self, directory: Path, prefix: str) -> None:
        self._directory = directory
        self._prefix = prefix
        self._lock = threading.Lock()
        self._settled = self._names()  # left by earlier runs, or already handed over
        self._closed = 0
        self._closed_bytes = 0
        self.newest: Path | None = None  # the segment ffmpeg is writing
        # ffmpeg expands this with strftime, in the container's time zone.
        self.pattern = f"{str(directory).replace('%', '%%')}/{prefix}%Y-%m-%d_%H-%M-%S{PARTIAL}"

    def _names(self) -> set[str]:
        with os.scandir(self._directory) as entries:
            return {e.name for e in entries if e.name.startswith(self._prefix) and e.name.endswith(PARTIAL)}

    def sweep(self, final: bool) -> tuple[int, int, list[Path]]:
        """Returns (bytes written, files written, segments closed since the last call).

        Names sort by time and ffmpeg only opens a segment after closing the
        previous one, so all but the newest are closed. After ffmpeg has
        exited (``final``) the newest is closed too.
        """
        with self._lock:
            fresh = sorted(self._names() - self._settled)
            current = None if final or not fresh else fresh.pop()
            closed = [self._directory / name for name in fresh]
            self._settled.update(fresh)
            self._closed += len(closed)
            self._closed_bytes += sum(_size(path) for path in closed)
            if current is None:
                return self._closed_bytes, self._closed, closed
            self.newest = self._directory / current
            return self._closed_bytes + _size(self.newest), self._closed + 1, closed


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _rendition(pick: Pick) -> tuple[str, str]:
    return pick.variant.quality, pick.variant.codec


async def _complete(work: Coroutine[None, None, None]) -> None:
    """Run ``work`` to its end even if the caller is cancelled meanwhile, then let that through."""
    task = asyncio.ensure_future(work)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError
    task.result()


async def _picture_size(ffprobe: str, path: Path | None) -> tuple[int, int] | None:
    """Width and height of the video in ``path``, or None while that cannot be told yet."""
    if path is None:
        return None
    command = [
        ffprobe, "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", str(path),
    ]  # fmt: skip
    try:
        process = await asyncio.create_subprocess_exec(*command, stdin=DEVNULL, stdout=PIPE, stderr=DEVNULL)
    except OSError:
        return None
    try:
        output, _ = await asyncio.wait_for(process.communicate(), 15)
    except asyncio.TimeoutError:
        return None
    finally:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
    match = re.search(rb"(\d+)x(\d+)", output)
    if match and int(match[1]) and int(match[2]):
        return int(match[1]), int(match[2])
    return None


async def _drain(stream: asyncio.StreamReader | None, tail: deque[str]) -> None:
    """Keep ffmpeg's stderr flowing and remember its last few lines."""
    while stream is not None:
        try:
            line = await stream.readline()
        except ValueError:  # a line longer than the reader's buffer
            continue
        if not line:
            return
        text = line.decode("utf-8", "replace").strip()
        if text:
            tail.append(_QUERY.sub("?…", text)[:300])
