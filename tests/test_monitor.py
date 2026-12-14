"""The per-channel watch loop and the optional logins."""

import asyncio
import time
import unittest

from streamcap.accounts import Accounts
from streamcap.errors import AuthInvalid, Blocked, NotFound, Unavailable
from streamcap.events import Events
from streamcap.models import Channel, Login, Settings
from streamcap.monitor import Monitor, Rejected
from streamcap.store import Store

from .helpers import FakeNotifier, FakeRecorder, FakeSource, Workspace, live, offline, until


class MonitorCase(Workspace):
    def setUp(self) -> None:
        super().setUp()
        self.store = Store(self.config.config_dir)
        self.source = FakeSource()
        self.sources = {"fake": self.source}
        self.events = Events()
        self.notifier = FakeNotifier()
        self.recorder = FakeRecorder()
        self.accounts = Accounts(self.store, self.sources, self.events, self.notifier)
        self.monitor = Monitor(self.store, self.sources, self.recorder, self.accounts, self.events, self.notifier)
        self.addAsyncCleanup(self.monitor.stop)
        subscription = self.events.subscribe()
        self.queue = subscription.__enter__()
        self.addCleanup(subscription.__exit__, None, None, None)

    def phase(self, channel_id: str) -> tuple[str, str]:
        view = next(c for c in self.monitor.snapshot() if c["id"] == channel_id)
        return view["phase"], view["detail"]

    def kinds(self) -> list[str]:
        kinds = []
        while not self.queue.empty():
            kinds.append(self.queue.get_nowait()[0])
        return kinds

    async def next_round(self, channel_id: str, expected: tuple[str, str]) -> None:
        calls = len(self.source.calls)
        self.monitor.check_now(channel_id)
        await until(lambda: len(self.source.calls) > calls and self.phase(channel_id) == expected)


class AddingTest(MonitorCase):
    async def test_add_validates_against_the_source(self):
        channel = await self.monitor.add("  @Streamer ")
        self.assertEqual((channel["handle"], channel["nickname"], channel["user_id"]), ("streamer", "Streamer", "1001"))
        self.assertEqual(channel["url"], "https://example.invalid/@streamer")
        await until(lambda: self.phase(channel["id"]) == ("offline", ""))
        self.assertEqual(len(self.source.calls), 1)  # the lookup that validated it is also its first check
        self.assertEqual(Store(self.config.config_dir).load(), True)
        self.assertIn("channel", self.kinds())

    async def test_add_rejects_bad_input(self):
        await self.monitor.add("streamer")
        for text, code in (
            ("", "unrecognised"),
            ("not a handle!", "unrecognised"),
            ("STREAMER", "duplicate"),
            ("@streamer", "duplicate"),
        ):
            with self.subTest(text), self.assertRaises(Rejected) as caught:
                await self.monitor.add(text)
            self.assertEqual(caught.exception.code, code)
        self.assertEqual(len(self.store.channels), 1)

    async def test_add_reports_unknown_and_unreachable_accounts(self):
        for error in (NotFound(), Unavailable("network error"), Blocked("HTTP 403")):
            self.source.script = [error]
            with self.subTest(error), self.assertRaises(type(error)):
                await self.monitor.add("ghost")
        self.assertEqual(self.store.channels, {})

    async def test_renamed_handle_is_stored_as_the_source_spells_it(self):
        self.source.script = [offline(handle="new.name")]
        channel = await self.monitor.add("old.name")
        self.assertEqual(channel["handle"], "new.name")


class WatchingTest(MonitorCase):
    async def test_live_channel_is_recorded_and_checked_again_afterwards(self):
        self.store.settings = Settings(notify_start=True, notify_end=True)
        self.source.script = [live("fake://x")]
        channel = await self.monitor.add("streamer")
        await until(lambda: self.recorder.active == 1)
        self.assertEqual(self.phase(channel["id"])[0], "recording")
        view = self.monitor.snapshot()[0]
        self.assertEqual((view["live"], view["title"], view["session"]["size"]), (True, "test broadcast", 1234))
        self.assertEqual(self.monitor.recording(), 1)
        self.assertGreater(self.store.channels[channel["id"]].last_live_at, 0)

        self.recorder.release.set()
        await until(lambda: self.phase(channel["id"]) == ("offline", ""))
        self.assertIsNone(self.monitor.snapshot()[0]["session"])
        self.assertIn("library", self.kinds())
        self.assertEqual(
            [title for title, _ in self.notifier.sent], ["Streamer 開播了，開始錄影", "Streamer 的直播錄影結束"]
        )

    async def test_withheld_broadcast_is_reported_not_recorded(self):
        self.source.script = [live(blocked="login_required")]
        channel = await self.monitor.add("streamer")
        await until(lambda: self.phase(channel["id"]) == ("blocked", "login_required"))
        self.assertEqual(self.recorder.recorded, [])
        self.assertEqual(len(self.notifier.sent), 1)
        self.source.default = live(blocked="login_required")
        await self.next_round(channel["id"], ("blocked", "login_required"))
        self.assertEqual(len(self.notifier.sent), 1)  # told once, not every minute

    async def test_account_that_disappears(self):
        channel = await self.monitor.add("streamer")
        await until(lambda: self.phase(channel["id"]) == ("offline", ""))
        self.source.default = NotFound()
        await self.next_round(channel["id"], ("missing", "not_found"))
        self.source.default = offline()
        await self.next_round(channel["id"], ("offline", ""))

    async def test_handle_taken_over_by_someone_else_is_not_recorded(self):
        channel = await self.monitor.add("streamer")
        await until(lambda: self.phase(channel["id"]) == ("offline", ""))
        self.source.default = live("fake://x", user_id="9999")
        await self.next_round(channel["id"], ("missing", "account_changed"))
        self.assertEqual(self.recorder.recorded, [])

    async def test_refusal_slows_everyone_down(self):
        channel = await self.monitor.add("streamer")
        await until(lambda: self.phase(channel["id"]) == ("offline", ""))
        self.source.default = Blocked("HTTP 429")
        await self.next_round(channel["id"], ("error", "blocked"))
        self.assertGreater(self.monitor._pace._next - time.monotonic(), 60)

    async def test_outage_is_shown_and_recovered_from(self):
        channel = await self.monitor.add("streamer")
        await until(lambda: self.phase(channel["id"]) == ("offline", ""))
        self.source.default = Unavailable("network error")
        await self.next_round(channel["id"], ("error", "unavailable"))
        self.source.default = offline()
        await self.next_round(channel["id"], ("offline", ""))

    async def test_low_disk_holds_recording_back(self):
        self.recorder.low = True
        self.source.script = [live("fake://x")]
        channel = await self.monitor.add("streamer")
        await until(lambda: self.phase(channel["id"]) == ("disk_full", ""))
        self.assertEqual(self.recorder.recorded, [])
        self.recorder.low = False
        self.source.script = [live("fake://x")]
        self.monitor.check_now(channel["id"])
        await until(lambda: self.recorder.active == 1)

    async def test_recorder_verdicts_are_shown(self):
        for verdict, expected in (("disk_full", ("disk_full", "")), ("lost", ("error", "lost"))):
            with self.subTest(verdict):
                self.recorder.result = verdict
                self.source.script = [live("fake://x")]
                channel = await self.monitor.add(f"streamer_{verdict}")
                await until(lambda: self.recorder.active == 1)
                self.recorder.release.set()
                await until(lambda: self.phase(channel["id"]) == expected)
                await self.monitor.remove(channel["id"])

    async def test_pause_stops_the_recording_and_resume_starts_over(self):
        self.source.script = [live("fake://x")]
        channel = await self.monitor.add("streamer")
        await until(lambda: self.recorder.active == 1)
        paused = await self.monitor.set_enabled(channel["id"], False)
        self.assertEqual((paused["phase"], paused["enabled"], self.recorder.active), ("paused", False, 0))
        self.assertFalse(Store(self.config.config_dir).load() and self.store.channels[channel["id"]].enabled)
        calls = len(self.source.calls)
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.source.calls), calls)  # a paused channel is left alone

        self.source.script = [live("fake://x")]
        await self.monitor.set_enabled(channel["id"], True)
        await until(lambda: self.recorder.active == 1)
        self.assertEqual(self.recorder.recorded, ["streamer", "streamer"])

    async def test_remove_stops_everything_for_that_channel(self):
        self.source.script = [live("fake://x")]
        channel = await self.monitor.add("streamer")
        await until(lambda: self.recorder.active == 1)
        self.kinds()
        await self.monitor.remove(channel["id"])
        self.assertEqual((self.recorder.active, self.monitor.snapshot(), self.store.channels), (0, [], {}))
        self.assertIn("remove", self.kinds())
        with self.assertRaises(KeyError):
            await self.monitor.remove(channel["id"])
        with self.assertRaises(KeyError):
            self.monitor.check_now("nope")

    async def test_restart_resumes_watching_and_respects_pauses(self):
        on, off = Channel(source="fake", handle="on"), Channel(source="fake", handle="off", enabled=False)
        self.store.channels = {on.id: on, off.id: off}
        self.source.default = offline("on")
        self.monitor.start()
        await until(lambda: self.phase(on.id) == ("offline", ""))
        self.assertEqual(self.phase(off.id), ("paused", ""))
        self.assertEqual([handle for handle, _ in self.source.calls], ["on"])

    async def test_a_bug_in_one_round_does_not_kill_the_watcher(self):
        channel = await self.monitor.add("streamer")
        await until(lambda: self.phase(channel["id"]) == ("offline", ""))
        self.source.default = RuntimeError("boom")
        with self.assertLogs("streamcap.monitor", "ERROR"):
            await self.next_round(channel["id"], ("error", "internal"))
        self.source.default = offline()
        await self.next_round(channel["id"], ("offline", ""))

    async def test_login_is_passed_to_the_source(self):
        self.store.logins["fake"] = Login(credential="sessionid=abc")
        await self.monitor.add("streamer")
        self.assertEqual(self.source.calls[0], ("streamer", "sessionid=abc"))


class AccountsTest(MonitorCase):
    async def test_login_is_validated_then_stored(self):
        login = await self.accounts.login("fake", "  sessionid=abc; other=1 ")
        self.assertEqual((login.username, login.valid), ("tester", True))
        self.assertEqual(self.accounts.credential("fake"), "sessionid=abc; other=1")
        self.assertEqual(self.accounts.public()["fake"]["username"], "tester")
        self.assertNotIn("credential", self.accounts.public()["fake"])
        self.assertIn("logins", self.kinds())
        reloaded = Store(self.config.config_dir)
        reloaded.load()
        self.assertEqual(reloaded.logins["fake"].credential, "sessionid=abc; other=1")

    async def test_rejected_login_changes_nothing(self):
        await self.accounts.login("fake", "sessionid=good")
        for pasted, reason in (("nothing useful", "missing_sessionid"), ("sessionid=expired", "session_expired")):
            with self.subTest(pasted), self.assertRaises(AuthInvalid) as caught:
                await self.accounts.login("fake", pasted)
            self.assertEqual(str(caught.exception), reason)
        self.assertEqual(self.accounts.credential("fake"), "sessionid=good")

    async def test_expired_login_is_flagged_and_no_longer_used(self):
        self.store.logins["fake"] = Login(credential="sessionid=expired", username="tester")
        await self.accounts.verify("fake")
        self.assertFalse(self.store.logins["fake"].valid)
        self.assertEqual(self.accounts.credential("fake"), "")
        self.assertEqual(len(self.notifier.sent), 1)
        await self.accounts.verify("fake")
        self.assertEqual(len(self.notifier.sent), 1)

    async def test_login_about_to_expire_is_announced_once(self):
        soon = int(time.time()) + 2 * 86400

        async def account(credential):
            from streamcap.models import Account

            return Account(username="tester", expires_at=soon)

        self.source.account = account
        self.store.logins["fake"] = Login(credential="sessionid=abc")
        await self.accounts.verify("fake")
        await self.accounts.verify("fake")
        self.assertEqual(len(self.notifier.sent), 1)
        self.assertIn("1 天", self.notifier.sent[0][1])

    async def test_logout(self):
        await self.accounts.login("fake", "sessionid=abc")
        self.accounts.logout("fake")
        self.assertEqual((self.accounts.credential("fake"), self.accounts.public()), ("", {}))


if __name__ == "__main__":
    unittest.main()
