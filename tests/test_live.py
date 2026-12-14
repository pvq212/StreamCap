"""The whole capture path with the real ffmpeg, against a local HTTP "live" stream."""

import asyncio
import re
import time
import unittest

from aiohttp import web
from aiohttp.test_utils import TestServer

from streamcap.models import Channel, Settings
from streamcap.postprocess import Postprocessor
from streamcap.recorder import Recorder, Timing

from .helpers import FakeSource, Workspace, live, make_video, needs_ffmpeg, probe


@needs_ffmpeg
class LiveStreamTest(Workspace):
    async def serve(self, first_viewer: str) -> str:
        """A "live" FLV that plays fine for everyone but the first viewer.

        The first one gets half of it, then is cut off without a goodbye
        (``"dropped"``, a CDN node going away) or is left waiting on a silent
        connection (``"silent"``).
        """
        clip = self.root / "clip.flv"
        make_video(clip, seconds=6, fmt="flv")
        data = clip.read_bytes()
        self.connections = 0

        async def stream(request: web.Request) -> web.StreamResponse:
            self.connections += 1
            first = self.connections == 1
            end = len(data) // 2 if first else len(data)
            response = web.StreamResponse(headers={"Content-Type": "video/x-flv"})
            await response.prepare(request)
            step = len(data) // 60
            for offset in range(0, end, step):  # about as fast as it plays
                await response.write(data[offset : min(offset + step, end)])
                await asyncio.sleep(0.05)
            if first and first_viewer == "dropped":
                request.transport.abort()
            elif first:
                await asyncio.sleep(3600)
            return response

        app = web.Application()
        app.add_routes([web.get("/live.flv", stream)])
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        return str(server.make_url("/live.flv"))

    async def test_a_silent_connection_is_noticed_and_replaced(self):
        url = await self.serve(first_viewer="silent")
        finished = []
        source = FakeSource()
        source.script = [live(url)]
        timing = Timing(tick=0.2, stall=2, stop_grace=8, healthy=1, give_up=30, retry=(0.2,))
        recorder = Recorder(self.config, Settings, finished.append, timing)

        started = time.monotonic()
        reason = await asyncio.wait_for(
            recorder.record(
                source, Channel(source="fake", handle="streamer"), live(url), lambda: "", lambda session: None
            ),
            60,
        )
        self.assertEqual((reason, self.connections, len(finished)), ("ended", 2, 2))
        # Half the clip, 2 s of silence, the stop, then the whole clip. An ffmpeg blocked on a dead
        # connection ignores one SIGINT; without the second it would sit out the 8 s grace as well.
        self.assertLess(time.monotonic() - started, 12)

    async def test_a_dropped_connection_costs_seconds_not_the_broadcast(self):
        url = await self.serve(first_viewer="dropped")
        settings = Settings()
        finished = []
        source = FakeSource()
        source.script = [live(url)]  # after the drop: still live. After that: offline.
        timing = Timing(tick=0.2, stall=5, stop_grace=3, healthy=1, give_up=30, retry=(0.2,))
        recorder = Recorder(self.config, lambda: settings, finished.append, timing)

        started = time.time()
        sizes = []
        reason = await asyncio.wait_for(
            recorder.record(
                source,
                Channel(source="fake", handle="streamer"),
                live(url),
                lambda: "",
                lambda session: sizes.append((session.width, session.height)),
            ),
            60,
        )
        self.assertEqual((reason, self.connections, len(finished)), ("ended", 2, 2))
        # The source advertised 405x720; what is shown is what the stream really carries.
        self.assertEqual((sizes[0], sizes[-1]), ((405, 720), (160, 120)))

        # Files are named after the local time each capture started.
        for path in finished:
            stamp = re.fullmatch(r"streamer_(\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d)\.rec\.ts", path.name)
            self.assertIsNotNone(stamp, path.name)
            named = time.mktime(time.strptime(stamp.group(1), "%Y-%m-%d_%H-%M-%S"))
            self.assertTrue(started - 2 <= named <= time.time() + 1, path.name)
        self.assertEqual(len({path.name for path in finished}), 2)

        worker = Postprocessor(self.config, lambda: settings, lambda: None)
        await worker.start()
        await worker.drain()
        await worker.stop()
        videos = sorted((self.config.download_dir / "Fake" / "streamer").iterdir())
        self.assertEqual([path.suffix for path in videos], [".mp4", ".mp4"])
        durations = [float(probe(path)["format"]["duration"]) for path in videos]
        self.assertAlmostEqual(durations[0], 3, delta=1.2)  # what arrived before the cut
        self.assertAlmostEqual(durations[1], 6, delta=1.2)  # the whole clip, after reconnecting
        for path in videos:
            self.assertEqual(sorted(stream["codec_name"] for stream in probe(path)["streams"]), ["aac", "h264"])


if __name__ == "__main__":
    unittest.main()
