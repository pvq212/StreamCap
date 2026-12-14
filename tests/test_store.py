import json
import stat
import unittest

from streamcap.legacy import import_legacy
from streamcap.models import Channel, Login, Settings
from streamcap.sources.tiktok import TikTok
from streamcap.store import Store, StoreError

from .helpers import Workspace

SESSION = "0123456789abcdef0123456789abcdef"


class SettingsTest(unittest.TestCase):
    def test_values_are_clamped_and_cleaned(self):
        settings = Settings.from_dict(
            {
                "check_interval": 1,
                "max_resolution": "720",
                "codec": "AV1",
                "segment_minutes": 99999,
                "output_format": " TS ",
                "min_free_gb": "nan",
                "proxy": "  http://10.0.0.1:8080 ",
                "telegram_token": 12345,
                "unknown": "ignored",
            }
        )
        self.assertEqual(settings.check_interval, 20)
        self.assertEqual(settings.max_resolution, 720)
        self.assertEqual(settings.codec, "h264")
        self.assertEqual(settings.segment_minutes, 720)
        self.assertEqual(settings.output_format, "ts")
        self.assertEqual(settings.min_free_gb, 2.0)
        self.assertEqual(settings.proxy, "http://10.0.0.1:8080")
        self.assertEqual(settings.telegram_token, "")

    def test_defaults(self):
        self.assertEqual(Settings.from_dict(None), Settings())
        self.assertEqual(Settings.from_dict(Settings().to_dict()), Settings())


class StoreTest(Workspace):
    def test_round_trip(self):
        store = Store(self.config.config_dir)
        self.assertFalse(store.load())
        channel = Channel(source="tiktok", handle="some.streamer", nickname="Some 主播", user_id="1")
        store.channels[channel.id] = channel
        store.logins["tiktok"] = Login(credential=f"sessionid={SESSION}", username="me", expires_at=5)
        store.settings = Settings(check_interval=90, codec="h265")
        store.save()

        again = Store(self.config.config_dir)
        self.assertTrue(again.load())
        self.assertEqual(again.channels, {channel.id: channel})
        self.assertEqual(again.logins, store.logins)
        self.assertEqual(again.settings, store.settings)

    def test_file_is_private_and_replaced_atomically(self):
        store = Store(self.config.config_dir)
        store.save()
        store.save()
        self.assertEqual(stat.S_IMODE(store.path.stat().st_mode), 0o600)
        self.assertEqual([p.name for p in self.config.config_dir.iterdir()], ["streamcap.json"])

    def test_unreadable_file_is_not_silently_replaced(self):
        store = Store(self.config.config_dir)
        store.path.write_text("{ not json")
        with self.assertRaises(StoreError):
            store.load()
        self.assertEqual(store.path.read_text(), "{ not json")

    def test_login_never_leaks_through_public(self):
        public = Login(credential="sessionid=secret", username="me").public()
        self.assertNotIn("credential", public)
        self.assertNotIn("secret", json.dumps(public))


class LegacyImportTest(Workspace):
    def write(self, name: str, data: object) -> None:
        (self.config.config_dir / name).write_text(json.dumps(data), encoding="utf-8")

    def test_imports_channels_login_and_proxy(self):
        self.write(
            "recordings.json",
            [
                {
                    "rec_id": "a",
                    "url": "https://www.tiktok.com/@Some.Streamer/live",
                    "streamer_name": "某主播",
                    "monitor_status": True,
                },
                {
                    "rec_id": "b",
                    "url": "https://www.tiktok.com/@paused_one/live",
                    "streamer_name": "P",
                    "monitor_status": False,
                },
                {
                    "rec_id": "c",
                    "url": "https://www.tiktok.com/@some.streamer/live",
                    "streamer_name": "dup",
                    "monitor_status": True,
                },
                {
                    "rec_id": "d",
                    "url": "https://live.douyin.com/123456",
                    "streamer_name": "other platform",
                    "monitor_status": True,
                },
                "garbage",
            ],
        )
        self.write("cookies.json", {"tiktok": f"sessionid={SESSION}; tt-target-idc=alisg", "douyin": "x=1"})
        self.write(
            "user_settings.json",
            {
                "enable_proxy": True,
                "proxy_address": "http://proxy.example:8080",
                "loop_time_seconds": "300",
                "delete_original": False,
                "telegram_enabled": False,
                "telegram_api_token": "should-not-be-imported",
                "stream_start_notification_enabled": True,
            },
        )
        before = {p.name: p.read_bytes() for p in self.config.config_dir.iterdir()}

        store = Store(self.config.config_dir)
        self.assertTrue(import_legacy(store, self.config.config_dir, {"tiktok": TikTok(http=None)}))

        channels = sorted(store.channels.values(), key=lambda c: c.handle)
        self.assertEqual(
            [(c.handle, c.nickname, c.enabled) for c in channels],
            [("paused_one", "P", False), ("some.streamer", "某主播", True)],
        )
        self.assertEqual(store.logins["tiktok"].credential, f"sessionid={SESSION}; tt-target-idc=alisg")
        self.assertEqual(store.settings.proxy, "http://proxy.example:8080")
        self.assertTrue(store.settings.notify_start)
        self.assertEqual(store.settings.telegram_token, "")
        # The old habits that caused trouble are not carried over.
        self.assertEqual((store.settings.check_interval, store.settings.keep_ts), (60, False))
        # And the old files are left exactly as they were.
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.config.config_dir.iterdir()})

    def test_nothing_to_import(self):
        store = Store(self.config.config_dir)
        self.assertFalse(import_legacy(store, self.config.config_dir, {"tiktok": TikTok(http=None)}))
        self.assertEqual(store.channels, {})

    def test_broken_legacy_files_do_not_stop_startup(self):
        (self.config.config_dir / "recordings.json").write_text("{ nope")
        self.write("cookies.json", {"tiktok": "no session in here"})
        store = Store(self.config.config_dir)
        self.assertTrue(import_legacy(store, self.config.config_dir, {"tiktok": TikTok(http=None)}))
        self.assertEqual((store.channels, store.logins), ({}, {}))


if __name__ == "__main__":
    unittest.main()
