"""Watches the channels: one task each, which checks, records, and checks again.

Checking and recording happen in turn inside a single task per channel, so
there is never a second check racing a recording that is starting or stopping.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass

from .accounts import Accounts
from .errors import Blocked, NotFound, SourceError
from .events import Events
from .models import Channel, LiveStatus
from .notify import Notifier
from .recorder import Recorder, Session
from .sources.base import LiveSource
from .store import Store

log = logging.getLogger(__name__)

LOOKUP_GAP = 0.5  # seconds between two lookups, over all channels
EAGER_FOR = 180.0  # after a broadcast ends, look again soon for this long...
EAGER_INTERVAL = 15.0  # ...this often: streamers who drop out tend to come right back
GONE_INTERVAL = 600.0  # how often to look for an account that does not exist
MAX_BACKOFF = 900.0

# Phases worth a notification when a channel enters them.
ISSUES = {
    "missing": "找不到帳號，可能已改名、被停權或刪除",
    "blocked": "正在直播，但這場直播無法錄影",
    "disk_full": "正在直播，但磁碟空間不足，無法錄影",
}


class Rejected(Exception):
    """What the user typed cannot become a channel. ``code`` says why."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass
class View:
    """What the UI shows for a channel right now. Not persisted."""

    # pending, offline, recording, blocked, disk_full, missing, error or paused
    phase: str = "pending"
    detail: str = ""
    checked_at: int = 0
    live: bool = False
    title: str = ""
    avatar: str = ""
    session: Session | None = None


class Pace:
    """Spaces calls at least ``gap`` seconds apart, whoever makes them.

    When the source refuses a call, nobody calls for a while: a minute at
    first, twice as long each time the first call after the pause is refused
    again. Callers queue up meanwhile and go one by one afterwards, so the
    first of them finds out whether the pause was long enough.
    """

    def __init__(self, gap: float, pause: float = 60.0, longest: float = MAX_BACKOFF) -> None:
        self._gap = gap
        self._pause = pause
        self._longest = longest
        self._next = 0.0
        self._refusals = 0  # in a row
        self._paused_at = 0.0
        self._paused_until = 0.0

    async def wait(self) -> float:
        """Returns when it is the caller's turn. The result goes to ``refused`` / ``answered``."""
        while True:
            now = time.monotonic()
            if now < self._paused_until:
                await asyncio.sleep(self._paused_until - now)
                continue
            slot = max(now, self._next)
            self._next = slot + self._gap
            if slot > now:
                await asyncio.sleep(slot - now)
                if time.monotonic() < self._paused_until:
                    continue  # someone ahead of us was refused meanwhile
            return time.monotonic()

    def refused(self, asked_at: float) -> None:
        if asked_at < self._paused_at:
            return  # asked before the current pause began: the same refusal, not a new one
        self._refusals += 1
        self._paused_at = time.monotonic()
        self._paused_until = self._paused_at + min(self._pause * 2 ** (self._refusals - 1), self._longest)

    def answered(self, asked_at: float) -> None:
        if asked_at >= self._paused_at:
            self._refusals = 0


class Monitor:
    def __init__(
        self,
        store: Store,
        sources: Mapping[str, LiveSource],
        recorder: Recorder,
        accounts: Accounts,
        events: Events,
        notifier: Notifier,
    ) -> None:
        self._store = store
        self._sources = sources
        self._recorder = recorder
        self._accounts = accounts
        self._events = events
        self._notifier = notifier
        self._tasks: dict[str, asyncio.Task] = {}
        self._wake: dict[str, asyncio.Event] = {}
        self._views: dict[str, View] = {}
        self._changes = asyncio.Lock()  # one add / pause / remove at a time
        self._pace = Pace(LOOKUP_GAP)

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        for channel in self._store.channels.values():
            self._views[channel.id] = View(phase="pending" if channel.enabled else "paused")
            if channel.enabled and channel.source in self._sources:
                self._spawn(channel)

    async def stop(self) -> None:
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # -- what the web layer uses -------------------------------------------

    def snapshot(self) -> list[dict]:
        return [self.describe(channel) for channel in self._store.channels.values()]

    def describe(self, channel: Channel) -> dict:
        source = self._sources.get(channel.source)
        view = self._views.get(channel.id) or View()
        return {**channel.to_dict(), "url": source.url(channel.handle) if source else "", **asdict(view)}

    def recording(self) -> int:
        return sum(view.phase == "recording" for view in self._views.values())

    async def add(self, text: str) -> dict:
        """Turn an id, an @handle or a link into a watched channel.

        Raises ``Rejected`` for input we cannot use and ``SourceError`` when
        the source says the account does not exist or cannot be reached.
        """
        text = text.strip()
        source = handle = None
        for source in self._sources.values():
            if handle := await source.expand(text):
                break
        if source is None or not handle:
            raise Rejected("unrecognised")
        if self._find(source.key, handle):
            raise Rejected("duplicate")
        # Asked before taking the lock: a slow source must not hold up pausing or removing.
        status = await source.status(handle, self._accounts.credential(source.key))
        handle = status.profile.handle or handle
        async with self._changes:
            if self._find(source.key, handle):
                raise Rejected("duplicate")
            channel = Channel(
                source=source.key,
                handle=handle,
                user_id=status.profile.user_id,
                nickname=status.profile.nickname,
            )
            self._store.channels[channel.id] = channel
            self._store.save()
            self._views[channel.id] = View(avatar=status.profile.avatar, live=status.live, title=status.title)
            self._spawn(channel, status)
            log.info("%s: added", channel.handle)
            return self.describe(channel)

    async def set_enabled(self, channel_id: str, enabled: bool) -> dict:
        async with self._changes:
            channel = self._store.channels[channel_id]
            if channel.enabled != enabled:
                channel.enabled = enabled
                self._store.save()
                if enabled:
                    self._views[channel_id] = View(avatar=self._views[channel_id].avatar)
                    self._spawn(channel)
                else:
                    await self._halt(channel_id)
                    self._show(channel, "paused")
            return self.describe(channel)

    async def remove(self, channel_id: str) -> None:
        async with self._changes:
            channel = self._store.channels.pop(channel_id)
            self._store.save()
            await self._halt(channel_id)
            self._views.pop(channel_id, None)
            self._wake.pop(channel_id, None)
            self._events.publish("remove", channel_id)
            log.info("%s: removed", channel.handle)

    def check_now(self, channel_id: str) -> None:
        self._store.channels[channel_id]  # KeyError for an unknown id
        if wake := self._wake.get(channel_id):
            wake.set()

    # -- the per-channel loop ----------------------------------------------

    def _spawn(self, channel: Channel, status: LiveStatus | None = None) -> None:
        self._wake[channel.id] = asyncio.Event()
        self._tasks[channel.id] = asyncio.create_task(self._watch(channel, status), name=f"watch:{channel.handle}")

    async def _halt(self, channel_id: str) -> None:
        if task := self._tasks.pop(channel_id, None):
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _watch(self, channel: Channel, status: LiveStatus | None = None) -> None:
        source = self._sources[channel.source]
        failures = 0
        eager_until = 0.0
        while True:
            delay = float(self._store.settings.check_interval)
            try:
                status = status or await self._lookup(source, channel)
                failures = 0
                if self._judge(channel, status):
                    await self._record(source, channel, status)
                    eager_until = time.monotonic() + EAGER_FOR
            except NotFound:
                self._show(channel, "missing", "not_found")
                delay = max(delay, GONE_INTERVAL)
            except Blocked as exc:
                self._show(channel, "error", exc.code)  # the shared pause decides when to ask again
            except SourceError as exc:
                failures += 1
                self._show(channel, "error", exc.code)
                delay = min(delay * 2 ** min(failures - 1, 5), MAX_BACKOFF)
            except Exception:
                log.exception("%s: unexpected failure, carrying on", channel.handle)
                self._show(channel, "error", "internal")
            status = None
            if time.monotonic() < eager_until:
                delay = min(delay, EAGER_INTERVAL)
            await self._nap(channel, delay * random.uniform(0.9, 1.1))

    async def _lookup(self, source: LiveSource, channel: Channel) -> LiveStatus:
        asked_at = await self._pace.wait()
        try:
            status = await source.status(channel.handle, self._accounts.credential(source.key))
        except Blocked:
            self._pace.refused(asked_at)  # about us, not about this channel: everyone slows down
            raise
        except NotFound:
            self._pace.answered(asked_at)
            raise
        self._pace.answered(asked_at)
        return status

    def _judge(self, channel: Channel, status: LiveStatus) -> bool:
        """Take in a fresh status. True means: start recording now."""
        view, profile = self._views[channel.id], status.profile
        if channel.user_id and profile.user_id and channel.user_id != profile.user_id:
            # Same handle, different person: the streamer renamed and someone took the name.
            self._show(channel, "missing", "account_changed")
            return False
        if (profile.user_id and not channel.user_id) or (profile.nickname and profile.nickname != channel.nickname):
            channel.user_id = channel.user_id or profile.user_id
            channel.nickname = profile.nickname or channel.nickname
            self._remember()
        view.avatar = profile.avatar or view.avatar
        view.live, view.title = status.live, status.title
        if not status.live:
            self._show(channel, "offline")
        elif not status.variants:
            self._show(channel, "blocked", status.blocked)
        elif self._recorder.disk_low():
            self._show(channel, "disk_full")
        else:
            return True
        return False

    async def _record(self, source: LiveSource, channel: Channel, status: LiveStatus) -> None:
        view = self._views[channel.id]
        name = channel.nickname or channel.handle
        channel.last_live_at = int(time.time())
        self._remember()
        self._show(channel, "recording")
        log.info("%s: live, recording", channel.handle)
        if self._store.settings.notify_start:
            self._notifier.send(f"{name} 開播了，開始錄影", status.title)

        def publish(session: Session) -> None:
            view.session = session
            self._emit(channel)

        reason = "stopped"
        try:
            reason = await self._recorder.record(
                source, channel, status, lambda: self._accounts.credential(source.key), publish
            )
        finally:
            session, view.session = view.session, None
            summary = _summary(session)
            log.info("%s: recording %s (%s)", channel.handle, reason, _log_summary(session))
            self._events.publish("library")

        view.live = False
        if reason == "disk_full":
            self._show(channel, "disk_full")
        elif reason == "lost":
            self._show(channel, "error", "lost")
        else:
            self._show(channel, "offline")
        if self._store.settings.notify_end:
            self._notifier.send(f"{name} 的直播錄影結束", summary)

    async def _nap(self, channel: Channel, seconds: float) -> None:
        wake = self._wake[channel.id]
        wake.clear()
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(wake.wait(), seconds)

    # -- helpers -----------------------------------------------------------

    def _remember(self) -> None:
        """Save what was just learnt about a channel. Never worth missing a broadcast for."""
        try:
            self._store.save()
        except OSError as exc:
            log.warning("could not save the channel list (%s), carrying on", exc)

    def _find(self, source: str, handle: str) -> Channel | None:
        return next((c for c in self._store.channels.values() if c.source == source and c.handle == handle), None)

    def _show(self, channel: Channel, phase: str, detail: str = "") -> None:
        view = self._views[channel.id]
        entered = phase != view.phase
        view.phase, view.detail = phase, detail
        if phase != "paused":
            view.checked_at = int(time.time())
        if phase != "recording":
            view.session = None
        self._emit(channel)
        if entered and phase in ISSUES and self._store.settings.notify_issues:
            self._notifier.send(f"{channel.nickname or channel.handle}：{ISSUES[phase]}", f"@{channel.handle}")

    def _emit(self, channel: Channel) -> None:
        if channel.id in self._store.channels:
            self._events.publish("channel", self.describe(channel))


def _log_summary(session: Session | None) -> str:
    if session is None:
        return "nothing captured"
    seconds = max(0, int(time.time()) - session.started_at)
    return f"{seconds}s, {session.size / 2**20:.1f} MB, {session.files} file(s)"


def _summary(session: Session | None) -> str:
    if session is None:
        return "沒有錄到內容"
    minutes = max(0, int(time.time()) - session.started_at) // 60
    length = f"{minutes // 60} 小時 {minutes % 60} 分" if minutes >= 60 else f"{minutes} 分鐘"
    size = f"{session.size / 2**30:.2f} GB" if session.size >= 2**30 else f"{session.size / 2**20:.0f} MB"
    return f"{length}，{size}，{session.files} 個檔案"
