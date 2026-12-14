"""Finishing recordings, with the real ffmpeg."""

import os
import time
import unittest

from streamcap.models import Settings
from streamcap.postprocess import Postprocessor
from streamcap.recorder import PARTIAL

from .helpers import Workspace, make_video, needs_ffmpeg, probe


@needs_ffmpeg
class PostprocessTest(Workspace):
    def setUp(self) -> None:
        super().setUp()
        self.settings = Settings()
        self.changes = 0
        self.folder = self.config.download_dir / "TikTok" / "streamer"
        self.folder.mkdir(parents=True)

    def capture(self, name: str = "streamer_2026-12-15_20-00-00", **video) -> "os.PathLike":
        path = self.folder / f"{name}{PARTIAL}"
        make_video(path, **video)
        return path

    def names(self) -> list[str]:
        return sorted(path.name for path in self.folder.iterdir())

    async def run_all(self, *paths) -> None:
        def changed() -> None:
            self.changes += 1

        worker = Postprocessor(self.config, lambda: self.settings, changed)
        await worker.start()
        for path in paths:
            worker.submit(path)
        await worker.drain()
        self.assertEqual(worker.pending, 0)
        await worker.stop()

    async def test_capture_becomes_a_playable_mp4(self):
        path = self.capture(seconds=3)
        recorded_at = time.time() - 3600
        os.utime(path, (recorded_at, recorded_at))
        await self.run_all(path)
        self.assertEqual(self.names(), ["streamer_2026-12-15_20-00-00.mp4"])
        info = probe(self.folder / "streamer_2026-12-15_20-00-00.mp4")
        self.assertIn("mp4", info["format"]["format_name"])
        self.assertAlmostEqual(float(info["format"]["duration"]), 3, delta=0.5)
        self.assertEqual(sorted(stream["codec_name"] for stream in info["streams"]), ["aac", "h264"])
        # The file is dated when the recording stopped, not when it was converted.
        self.assertAlmostEqual((self.folder / self.names()[0]).stat().st_mtime, recorded_at, delta=2)
        self.assertGreaterEqual(self.changes, 1)

    async def test_keep_ts_keeps_both(self):
        self.settings = Settings(keep_ts=True)
        await self.run_all(self.capture())
        self.assertEqual(self.names(), ["streamer_2026-12-15_20-00-00.mp4", "streamer_2026-12-15_20-00-00.ts"])

    async def test_ts_output_just_drops_the_working_suffix(self):
        self.settings = Settings(output_format="ts")
        await self.run_all(self.capture())
        self.assertEqual(self.names(), ["streamer_2026-12-15_20-00-00.ts"])

    async def test_unconvertible_capture_is_kept_as_ts(self):
        path = self.folder / f"streamer_2026-12-15_21-00-00{PARTIAL}"
        path.write_bytes(os.urandom(50_000))
        await self.run_all(path)
        self.assertEqual(self.names(), ["streamer_2026-12-15_21-00-00.ts"])
        self.assertEqual((self.folder / self.names()[0]).stat().st_size, 50_000)

    async def test_empty_capture_is_dropped(self):
        path = self.folder / f"streamer_2026-12-15_21-00-00{PARTIAL}"
        path.touch()
        await self.run_all(path, self.folder / f"never-existed{PARTIAL}")
        self.assertEqual(self.names(), [])

    async def test_never_overwrites_an_existing_file(self):
        (self.folder / "streamer_2026-12-15_20-00-00.mp4").write_bytes(b"earlier")
        await self.run_all(self.capture())
        self.assertEqual(self.names(), ["streamer_2026-12-15_20-00-00.mp4", "streamer_2026-12-15_20-00-00_2.mp4"])
        self.assertEqual((self.folder / "streamer_2026-12-15_20-00-00.mp4").read_bytes(), b"earlier")

    async def test_startup_recovers_what_the_last_run_left(self):
        self.capture("streamer_2026-12-15_20-00-00")
        self.capture("streamer_2026-12-15_20-30-00")
        (self.folder / "streamer_2026-12-15_20-00-00.mp4.part").write_bytes(b"half a conversion")
        (self.folder / "streamer_2026-12-15_20-30-00_2.mp4.part").write_bytes(b"half a conversion")
        (self.folder / "someone-elses-download.mp4.part").write_bytes(b"another program's, not ours")
        (self.folder / "legacy_2026-01-01_00-00-00_000.ts").write_bytes(b"from the old version, not ours")
        await self.run_all()
        self.assertEqual(
            self.names(),
            [
                "legacy_2026-01-01_00-00-00_000.ts",
                "someone-elses-download.mp4.part",
                "streamer_2026-12-15_20-00-00.mp4",
                "streamer_2026-12-15_20-30-00.mp4",
            ],
        )

    async def test_hevc_gets_the_tag_apple_players_need(self):
        try:
            path = self.capture(codec="libx265")
        except Exception:
            self.skipTest("this ffmpeg has no libx265")
        await self.run_all(path)
        info = probe(self.folder / "streamer_2026-12-15_20-00-00.mp4")
        video = next(stream for stream in info["streams"] if stream["codec_name"] == "hevc")
        self.assertEqual(video["codec_tag_string"], "hvc1")


if __name__ == "__main__":
    unittest.main()
