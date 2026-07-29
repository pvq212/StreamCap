# ruff: noqa: PT009

import asyncio
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.core.recording.record_manager import RecordingManager


class RecordingCoordinationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.manager = RecordingManager.__new__(RecordingManager)
        self.manager.active_recorders = {}
        self.manager._active_recorders_lock = threading.Lock()
        self.manager._checking_recorders = set()
        self.manager._checking_recorders_lock = threading.Lock()

    async def test_duplicate_live_check_is_skipped(self):
        started = asyncio.Event()
        release = asyncio.Event()
        recording = SimpleNamespace(rec_id="demo", url="https://example.test/live", is_checking=False)

        async def run_once(_recording):
            started.set()
            await release.wait()

        self.manager._check_if_live_once = AsyncMock(side_effect=run_once)
        first = asyncio.create_task(self.manager.check_if_live(recording))
        await started.wait()

        await self.manager.check_if_live(recording)
        release.set()
        await first

        self.manager._check_if_live_once.assert_awaited_once_with(recording)
        self.assertFalse(recording.is_checking)

    async def test_only_owner_can_release_active_recorder(self):
        owner = object()
        stale = object()

        self.assertTrue(self.manager.claim_active_recorder("demo", owner))
        self.assertFalse(self.manager.claim_active_recorder("demo", stale))
        self.assertFalse(self.manager.release_active_recorder("demo", stale))
        self.assertIs(self.manager.get_active_recorder("demo"), owner)
        self.assertTrue(self.manager.release_active_recorder("demo", owner))
        self.assertIsNone(self.manager.get_active_recorder("demo"))


if __name__ == "__main__":
    unittest.main()
