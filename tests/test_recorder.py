"""The recorder's reconnect logic, driven by a scripted stand-in for ffmpeg."""

import asyncio
import dataclasses
import signal
import time
import unittest
from pathlib import Path
from unittest import mock

from streamcap.errors import NotFound, Unavailable
from streamcap.models import Channel, Settings
from streamcap.recorder import PARTIAL, Recorder, Session, Timing

from .helpers import FakeSource, Workspace, fake_ffmpeg, live

FAST = Timing(tick=0.05, stall=0.4, stop_grace=0.5, healthy=0.15, give_up=30, retry=(0.01, 0.02), spacing=0)


def stream(tag: str, **options) -> str:
    query = "&".join(f"{key}={value}" for key, value in {"tag": tag, **options}.items())
    return f"fake://stream?{query}"


GOOD = dict(segments=1, chunks=6, interval=0.05)  # a capture long enough to count as healthy
DEAD = dict(segments=0, code=1, say="Server returned 404 Not Found")


class RecorderTest(Workspace):
    def setUp(self) -> None:
        super().setUp()
        self.settings = Settings()
        self.source = FakeSource()
        self.channel = Channel(source="fake", handle="streamer")
        self.finished: list[Path] = []
        self.sessions: list[Session] = []
        self.timing = FAST
        self.on_data = None  # called on every progress report once something has been written
        self.folder = self.config.download_dir / "Fake" / "streamer"

    def recorder(self) -> Recorder:
        config = self.config.__class__(**{**vars(self.config), "ffmpeg": fake_ffmpeg(self.root)})
        return Recorder(config, lambda: self.settings, self.finished.append, self.timing)

    async def record(self, status) -> str:
        def publish(session: Session) -> None:
            self.sessions.append(dataclasses.replace(session))  # a snapshot of what the UI was told
            if session.size and self.on_data:
                self.on_data()

        return await asyncio.wait_for(
            self.recorder().record(self.source, self.channel, status, lambda: "", publish), timeout=20
        )

    def tags(self) -> list[str]:
        return [path.read_bytes()[:1].decode() for path in self.finished]

    async def test_records_until_the_broadcast_ends(self):
        reason = await self.record(live(stream("a", segments=2, chunks=3)))
        self.assertEqual(reason, "ended")
        self.assertEqual(len(self.finished), 2)
        self.assertEqual(sorted(self.finished), sorted(self.folder.iterdir()))
        self.assertTrue(
            all(path.name.startswith("streamer_") and path.name.endswith(PARTIAL) for path in self.finished)
        )
        session = self.sessions[-1]
        self.assertEqual((session.files, session.size, session.reconnects), (2, 2 * 3001, 0))
        self.assertEqual(
            (session.room_id, session.title, session.height), ("7000000000000000001", "test broadcast", 720)
        )
        self.assertFalse(session.connected)
        self.assertEqual(len(self.source.calls), 1)

    async def test_reconnects_at_once_when_the_stream_drops(self):
        self.source.script = [live(stream("b", **GOOD)), live(stream("c", **GOOD))]
        started = time.monotonic()
        reason = await self.record(live(stream("a", **GOOD)))
        self.assertEqual(reason, "ended")
        self.assertEqual(self.tags(), ["a", "b", "c"])
        self.assertEqual(self.sessions[-1].reconnects, 2)
        self.assertEqual(self.sessions[-1].files, 3)
        self.assertLess(time.monotonic() - started, 3)  # three captures of 0.3 s each, no waiting in between
        self.assertTrue(any(session.connected for session in self.sessions))

    async def test_a_stalled_capture_is_killed_and_restarted(self):
        self.source.script = [live(stream("b", **GOOD))]
        reason = await self.record(live(stream("a", segments=1, chunks=2, end="hang")))
        self.assertEqual(reason, "ended")
        self.assertEqual(self.tags(), ["a", "b"])

    async def test_a_capture_that_never_produces_a_file_counts_as_stalled(self):
        self.source.script = [live(stream("b", **GOOD))]
        reason = await self.record(live(stream("a", segments=0, end="hang")))
        self.assertEqual(reason, "ended")
        self.assertEqual(self.tags(), ["b"])

    async def test_a_dead_url_falls_back_to_the_next_one(self):
        both = live(stream("dead", **DEAD), stream("good", **GOOD))
        self.source.script = [both]
        reason = await self.record(both)
        self.assertEqual(reason, "ended")
        self.assertEqual(self.tags(), ["g"])

    async def test_a_short_outage_does_not_cost_the_picture_quality(self):
        # The best rendition works, then everything is down for a moment, then everything is back.
        self.source.script = [
            live(stream("down", **DEAD), stream("low", **GOOD)),
            live(stream("best", **GOOD), stream("low", **GOOD)),
        ]
        reason = await self.record(live(stream("a", **GOOD), stream("low", **GOOD)))
        self.assertEqual(reason, "ended")
        self.assertEqual(self.tags(), ["a", "b"])

    async def test_an_outage_that_lasts_settles_for_another_rendition(self):
        self.timing = Timing(**{**vars(FAST), "settle": 0})
        self.source.script = [
            live(stream("down", **DEAD), stream("low", **GOOD)),
            live(stream("down", **DEAD), stream("low", **GOOD)),
        ]
        reason = await self.record(live(stream("a", **GOOD), stream("low", **GOOD)))
        self.assertEqual(reason, "ended")
        self.assertEqual(self.tags(), ["a", "l"])

    async def test_keeps_recording_while_the_source_is_unreachable(self):
        self.source.script = [Unavailable("network error"), Unavailable("network error")]
        reason = await self.record(live(stream("a", **GOOD)))
        self.assertEqual(reason, "ended")
        self.assertEqual(self.tags(), ["a", "a", "a"])  # same stream URL, tried again

    async def test_a_vanished_account_ends_the_session(self):
        self.source.script = [NotFound()]
        self.assertEqual(await self.record(live(stream("a", **GOOD))), "ended")

    async def test_streams_withheld_mid_broadcast_end_the_session(self):
        self.source.script = [live(blocked="subscribers_only")]
        self.assertEqual(await self.record(live(stream("a", **GOOD))), "ended")

    async def test_gives_up_when_the_source_says_live_but_nothing_comes(self):
        self.timing = Timing(**{**vars(FAST), "give_up": 0.5})
        self.source.default = live(stream("dead", **DEAD))
        reason = await self.record(self.source.default)
        self.assertEqual(reason, "lost")
        self.assertEqual(self.finished, [])

    async def test_stops_when_the_disk_is_nearly_full(self):
        def disk_fills_up() -> None:
            self.settings = Settings(min_free_gb=10_000_000)

        self.on_data = disk_fills_up
        reason = await self.record(live(stream("a", segments=1, chunks=2, end="hang")))
        self.assertEqual(reason, "disk_full")
        self.assertEqual(self.tags(), ["a"])  # what was captured is kept

    async def test_does_not_keep_capturing_onto_a_full_disk(self):
        self.settings = Settings(min_free_gb=10_000_000)
        started = time.monotonic()
        reason = await self.record(live(stream("a", segments=1, chunks=1000, interval=0.05)))
        self.assertEqual(reason, "disk_full")
        self.assertLess(time.monotonic() - started, 5)

    async def test_cancelling_stops_ffmpeg_and_hands_the_file_over(self):
        # ffmpeg exits on SIGINT; blocked on a dead connection it takes a second one; else it is killed.
        for manners, code in (("", 255), ("second", 255), ("ignore", -signal.SIGKILL)):
            with self.subTest(sigint=manners or "obeyed"):
                self.finished.clear()
                self.sessions.clear()
                processes = []
                spawn = asyncio.create_subprocess_exec

                async def spy(*args, **kwargs):
                    processes.append((args[0], await spawn(*args, **kwargs)))
                    return processes[-1][1]

                url = stream("a", segments=1, chunks=2, end="hang", **({"sigint": manners} if manners else {}))
                with mock.patch("asyncio.create_subprocess_exec", spy):
                    task = asyncio.create_task(self.record(live(url)))
                    while not any(session.size for session in self.sessions):
                        await asyncio.sleep(0.02)
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                for _, process in processes:
                    self.assertIsNotNone(process.returncode)  # neither ffmpeg nor ffprobe left running
                ffmpeg = [process for program, process in processes if Path(program).name == "ffmpeg"]
                self.assertEqual([process.returncode for process in ffmpeg], [code])
                self.assertEqual(self.tags(), ["a"])

    async def test_cancelling_while_a_capture_is_being_closed_still_hands_the_file_over(self):
        url = stream("a", segments=1, chunks=2, end="hang", sigint="ignore")
        task = asyncio.create_task(self.record(live(url)))
        while not any(session.size for session in self.sessions):
            await asyncio.sleep(0.02)
        # 0.4 s without data and the watchdog starts stopping ffmpeg, which takes this one a second.
        await asyncio.sleep(0.8)
        self.assertEqual(self.finished, [])
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.tags(), ["a"])

    async def test_earlier_files_are_never_handed_over_twice(self):
        self.folder.mkdir(parents=True)
        (self.folder / f"streamer_2020-01-01_00-00-00{PARTIAL}").write_bytes(b"old")
        self.source.script = [live(stream("b", **GOOD))]
        await self.record(live(stream("a", **GOOD)))
        self.assertEqual(self.tags(), ["a", "b"])
        self.assertEqual(len(set(self.finished)), 2)

    async def test_command_line(self):
        self.settings = Settings(segment_minutes=10, proxy="http://10.0.0.1:8080")
        command = self.recorder()._command("https://pull/x.flv?sign=1", self.source, "/data/100%%/x_%Y.rec.ts")
        self.assertEqual(command[command.index("-i") + 1], "https://pull/x.flv?sign=1")
        self.assertEqual(command[command.index("-segment_time") + 1], "600")
        self.assertEqual(command[command.index("-http_proxy") + 1], "http://10.0.0.1:8080")
        self.assertLess(command.index("-http_proxy"), command.index("-i"))  # input options go before the input
        flush = command.index("+flush_packets")
        self.assertGreater(flush, command.index("-i"))  # an output option: every packet reaches the disk at once
        self.assertEqual(command[-1], "/data/100%%/x_%Y.rec.ts")
        for flag in ("-re", "-reconnect", "-reconnect_streamed", "-y"):
            self.assertNotIn(flag, command)

        self.settings = Settings(segment_minutes=0)
        command = self.recorder()._command("u", self.source, "p")
        self.assertGreater(int(command[command.index("-segment_time") + 1]), 7 * 86400)
        self.assertNotIn("-http_proxy", command)


if __name__ == "__main__":
    unittest.main()
