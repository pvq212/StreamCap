"""Shared test doubles. Nothing in the test suite touches the network."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from streamcap.config import Config
from streamcap.errors import AuthInvalid, Unavailable
from streamcap.http import Reply
from streamcap.models import Account, LiveStatus, Profile, StreamVariant
from streamcap.sources.base import LiveSource

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
needs_ffmpeg = unittest.skipUnless(FFMPEG and FFPROBE, "ffmpeg is not installed")


def fake_ffmpeg(directory: Path) -> str:
    """An executable that behaves like the scripted ffmpeg in ``fake_ffmpeg.py``."""
    script = directory / "ffmpeg"
    script.write_text(f'#!/bin/sh\nexec {sys.executable} {Path(__file__).with_name("fake_ffmpeg.py")} "$@"\n')
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return str(script)


class Workspace(unittest.IsolatedAsyncioTestCase):
    """A test with its own config / downloads / logs folders."""

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name)
        self.config = Config(
            config_dir=self.root / "config",
            download_dir=self.root / "downloads",
            log_dir=self.root / "logs",
            ffmpeg=FFMPEG or "ffmpeg",
            ffprobe=FFPROBE or "ffprobe",
        )
        for directory in (self.config.config_dir, self.config.download_dir, self.config.log_dir):
            directory.mkdir()


def variant(
    url: str = "fake://stream", *, quality: str = "hd", codec: str = "h264", height: int = 720
) -> StreamVariant:
    return StreamVariant(
        quality=quality, codec=codec, bitrate=height * 2000, width=height * 9 // 16, height=height, flv=url
    )


def profile(handle: str = "streamer", user_id: str = "1001") -> Profile:
    return Profile(user_id=user_id, handle=handle, nickname=handle.title(), avatar="https://example.invalid/a.jpg")


def offline(handle: str = "streamer", user_id: str = "1001") -> LiveStatus:
    return LiveStatus(profile=profile(handle, user_id), live=False)


def live(*urls: str, handle: str = "streamer", user_id: str = "1001", blocked: str = "") -> LiveStatus:
    return LiveStatus(
        profile=profile(handle, user_id),
        live=True,
        room_id="7000000000000000001",
        title="test broadcast",
        started_at=int(time.time()),
        variants=tuple(variant(url, quality=f"q{index}", height=720 - index) for index, url in enumerate(urls)),
        blocked=blocked,
    )


class FakeSource(LiveSource):
    """Answers ``status()`` from a script, then keeps repeating ``default``."""

    key = "fake"
    name = "Fake"

    def __init__(self) -> None:
        self.script: list[LiveStatus | Exception] = []
        self.default: LiveStatus | Exception = offline()
        self.calls: list[tuple[str, str]] = []

    def parse(self, text: str) -> str | None:
        text = text.strip().removeprefix("@").lower()
        return text if re.fullmatch(r"[a-z0-9_.]{2,24}", text) else None

    def url(self, handle: str) -> str:
        return f"https://example.invalid/@{handle}"

    async def status(self, handle: str, credential: str = "") -> LiveStatus:
        self.calls.append((handle, credential))
        answer = self.script.pop(0) if self.script else self.default
        if isinstance(answer, Exception):
            raise answer
        return answer

    def normalize_credential(self, text: str) -> str:
        if "sessionid=" not in text:
            raise AuthInvalid("missing_sessionid")
        return text.strip()

    async def account(self, credential: str) -> Account:
        if "expired" in credential:
            raise AuthInvalid("session_expired")
        return Account(username="tester", nickname="Tester", expires_at=int(time.time()) + 90 * 86400)


class FakeHttp:
    """Replays canned replies. ``routes`` maps a URL fragment to a reply or a list of replies."""

    def __init__(self, routes: dict[str, object]) -> None:
        self.routes = routes
        self.requests: list[dict] = []

    async def get(self, url, *, params=None, headers=None, follow=True) -> Reply:
        self.requests.append({"url": url, "params": dict(params or {}), "headers": dict(headers or {})})
        for fragment, answer in self.routes.items():
            if fragment in url:
                if isinstance(answer, list):
                    answer = answer.pop(0) if len(answer) > 1 else answer[0]
                if isinstance(answer, Exception):
                    raise answer
                if isinstance(answer, Reply):
                    return answer
                return Reply(200, json.dumps(answer), {})
        raise Unavailable(f"no canned reply for {url}")

    async def post_json(self, url: str, payload: dict) -> int:
        self.requests.append({"url": url, "payload": payload})
        return 200


def make_video(path: Path, seconds: float = 3, codec: str = "libx264", fmt: str = "mpegts") -> None:
    """A tiny real clip (test pattern + tone), for tests that run the real ffmpeg."""
    command = [
        FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", f"testsrc=size=160x120:rate=15:duration={seconds}",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
        "-c:v", codec, "-preset", "ultrafast", "-g", "15", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "32k", "-f", fmt, str(path),
    ]  # fmt: skip
    subprocess.run(command, check=True, capture_output=True)  # captured: x265 chats on stderr regardless


def probe(path: Path) -> dict:
    entries = "format=duration,format_name:stream=codec_name,codec_tag_string"
    command = [FFPROBE, "-v", "error", "-show_entries", entries, "-of", "json", str(path)]
    return json.loads(subprocess.run(command, check=True, capture_output=True, text=True).stdout)


class FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def send(self, title: str, body: str = "") -> None:
        self.sent.append((title, body))

    async def deliver(self, title: str, body: str = "") -> dict[str, str]:
        self.sent.append((title, body))
        return {"telegram": "ok"}


class FakeRecorder:
    """Pretends to record until the test lets go of it."""

    def __init__(self) -> None:
        self.low = False
        self.result = "ended"
        self.recorded: list[str] = []
        self.active = 0
        self.release = asyncio.Event()

    def disk_low(self) -> bool:
        return self.low

    async def record(self, source, channel, status, credential, publish) -> str:
        from streamcap.recorder import Session

        self.recorded.append(channel.handle)
        self.active += 1
        try:
            publish(Session(started_at=int(time.time()), size=1234, files=1, connected=True))
            await self.release.wait()
            self.release.clear()
            return self.result
        finally:
            self.active -= 1


async def until(condition, timeout: float = 5.0) -> None:
    """Wait for something another task is about to do."""
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition was not met in time")
        await asyncio.sleep(0.005)
