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
    async def test_a_dropped_connection_costs_seconds_not_the_broadcast(self):
        clip = self.root / "clip.flv"
        make_video(clip, seconds=6, fmt="flv")
        data = clip.read_bytes()
        connections = 0

        async def stream(request: web.Request) -> web.StreamResponse:
            """Serve the clip about as fast as it plays; the first viewer is cut off halfway."""
            nonlocal connections
            connections += 1
            end = len(data) // 2 if connections == 1 else len(data)
            response = web.StreamResponse(headers={"Content-Type": "video/x-flv"})
            await response.prepare(request)
            step = len(data) // 60
            for offset in range(0, end, step):
                await response.write(data[offset : min(offset + step, end)])
                await asyncio.sleep(0.05)
            if connections == 1:
                request.transport.abort()  # no goodbye, like a CDN node going away
            return response

        app = web.Application()
        app.add_routes([web.get("/live.flv", stream)])
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        url = str(server.make_url("/live.flv"))

        settings = Settings()
        finished = []
        source = FakeSource()
        source.script = [live(url)]  # after the drop: still live. After that: offline.
        timing = Timing(tick=0.2, stall=5, stop_grace=3, healthy=1, give_up=30, retry=(0.2,))
        recorder = Recorder(self.config, lambda: settings, finished.append, timing)

        started = time.time()
        reason = await asyncio.wait_for(
            recorder.record(
                source, Channel(source="fake", handle="streamer"), live(url), lambda: "", lambda session: None
            ),
            60,
        )
        self.assertEqual((reason, connections, len(finished)), ("ended", 2, 2))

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
