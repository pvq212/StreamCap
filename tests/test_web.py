"""The HTTP API, end to end through a real aiohttp server on a local port."""

import asyncio
import dataclasses
import json
import time
import unittest
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from streamcap.accounts import Accounts
from streamcap.events import Events
from streamcap.library import Library
from streamcap.monitor import Monitor
from streamcap.postprocess import Postprocessor
from streamcap.recorder import PARTIAL
from streamcap.store import Store
from streamcap.web import Services, create_app

from .helpers import FakeNotifier, FakeRecorder, FakeSource, Workspace, live, until

JSON = {"Content-Type": "application/json"}


class WebCase(Workspace):
    password = ""
    hosts = frozenset({"streamcap.example.org"})

    async def asyncSetUp(self) -> None:
        self.config = dataclasses.replace(self.config, password=self.password, hosts=self.hosts)
        self.store = Store(self.config.config_dir)
        self.source = FakeSource()
        sources = {"fake": self.source}
        self.events = Events()
        self.notifier = FakeNotifier()
        self.recorder = FakeRecorder()
        accounts = Accounts(self.store, sources, self.events, self.notifier)
        self.monitor = Monitor(self.store, sources, self.recorder, accounts, self.events, self.notifier)
        self.services = Services(
            config=self.config,
            store=self.store,
            sources=sources,
            monitor=self.monitor,
            accounts=accounts,
            events=self.events,
            notifier=self.notifier,
            library=Library(self.config.download_dir),
            postprocessor=Postprocessor(self.config, lambda: self.store.settings, lambda: None),
        )
        self.client = TestClient(TestServer(create_app(self.services)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.addAsyncCleanup(self.monitor.stop)
        self.addCleanup(self.events.close)

    async def call(self, method: str, path: str, body: object = None, **kwargs) -> tuple[int, dict]:
        if body is not None:
            kwargs.update(data=json.dumps(body), headers={**JSON, **kwargs.pop("headers", {})})
        async with self.client.request(method, path, **kwargs) as response:
            return response.status, await response.json()

    def recording_file(self, name: str, content: bytes = b"video") -> str:
        folder = self.config.download_dir / "Fake" / "streamer"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(content)
        return f"Fake/streamer/{name}"


class ApiTest(WebCase):
    async def test_page_and_assets_are_served_with_a_strict_policy(self):
        async with self.client.get("/") as response:
            self.assertEqual(response.status, 200)
            self.assertIn("text/html", response.headers["Content-Type"])
            policy = response.headers["Content-Security-Policy"]
            self.assertIn("default-src 'self'", policy)
            self.assertNotIn("unsafe", policy)
            self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
            page = await response.text()
        for asset in ("/static/app.js", "/static/app.css"):
            self.assertIn(asset, page)
            async with self.client.get(asset) as response:
                self.assertEqual(response.status, 200)
        async with self.client.get("/healthz") as response:
            self.assertEqual(await response.text(), "ok")

    async def test_state_snapshot(self):
        status, state = await self.call("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertEqual((state["channels"], state["logins"], state["converting"]), ([], {}, 0))
        self.assertEqual(state["sources"], [{"key": "fake", "name": "Fake"}])
        self.assertGreater(state["disk"]["total"], 0)
        self.assertEqual(state["settings"]["check_interval"], 60)

    async def test_channel_lifecycle(self):
        status, channel = await self.call("POST", "/api/channels", {"input": "@Streamer"})
        self.assertEqual((status, channel["handle"]), (201, "streamer"))
        for text, expected in (
            ("@streamer", (409, "duplicate")),
            ("no good!", (400, "unrecognised")),
            ("", (400, "unrecognised")),
            (5, (400, "unrecognised")),
        ):
            status, error = await self.call("POST", "/api/channels", {"input": text})
            self.assertEqual((status, error["error"]), expected)

        status, paused = await self.call("PATCH", f"/api/channels/{channel['id']}", {"enabled": False})
        self.assertEqual((status, paused["phase"]), (200, "paused"))
        status, _ = await self.call("PATCH", f"/api/channels/{channel['id']}", {"enabled": "yes"})
        self.assertEqual(status, 400)
        status, _ = await self.call("POST", f"/api/channels/{channel['id']}/check", {})
        self.assertEqual(status, 200)
        status, _ = await self.call("DELETE", f"/api/channels/{channel['id']}")
        self.assertEqual(status, 200)
        for method, path in (
            ("DELETE", "/api/channels/x"),
            ("PATCH", "/api/channels/x"),
            ("POST", "/api/channels/x/check"),
        ):
            status, error = await self.call(method, path, {"enabled": True})
            self.assertEqual((status, error["error"]), (404, "not_found"))
        self.assertEqual((await self.call("GET", "/api/state"))[1]["channels"], [])

    async def test_source_problems_have_their_own_status(self):
        from streamcap.errors import Blocked, NotFound, Unavailable

        for error, expected in ((NotFound(), 404), (Unavailable("network error"), 502), (Blocked("HTTP 429"), 503)):
            self.source.script = [error]
            status, body = await self.call("POST", "/api/channels", {"input": "ghost"})
            self.assertEqual((status, body["error"]), (expected, error.code))

    async def test_settings_are_validated_and_secrets_never_come_back(self):
        status, settings = await self.call(
            "PUT", "/api/settings", {"check_interval": 5, "codec": "h265", "telegram_token": "123:secret", "bogus": 1}
        )
        self.assertEqual((status, settings["check_interval"], settings["codec"]), (200, 20, "h265"))
        self.assertEqual((settings["telegram_token"], settings["telegram_token_set"]), ("", True))
        self.assertNotIn("bogus", settings)
        self.assertEqual(self.store.settings.telegram_token, "123:secret")
        self.assertNotIn("123:secret", json.dumps((await self.call("GET", "/api/state"))[1]))

        await self.call("PUT", "/api/settings", {"telegram_token": None, "segment_minutes": 10})
        self.assertEqual((self.store.settings.telegram_token, self.store.settings.segment_minutes), ("123:secret", 10))
        status, settings = await self.call("PUT", "/api/settings", {"telegram_token": ""})
        self.assertEqual((self.store.settings.telegram_token, settings["telegram_token_set"]), ("", False))

        for bad, code in (({"proxy": "socks5://10.0.0.1:1080"}, "invalid_proxy"), ({"proxy": "10.0.0.1:8080"}, "invalid_proxy"),
                          ({"ntfy_url": "ftp://x/y"}, "invalid_ntfy_url")):  # fmt: skip
            status, error = await self.call("PUT", "/api/settings", bad)
            self.assertEqual((status, error["error"]), (400, code))
        self.assertEqual(self.store.settings.proxy, "")
        self.assertEqual(Store(self.config.config_dir).load(), True)

    async def test_login_with_a_pasted_cookie(self):
        status, login = await self.call("PUT", "/api/logins/fake", {"credential": "sessionid=abc"})
        self.assertEqual((status, login["username"], login["valid"]), (200, "tester", True))
        self.assertNotIn("abc", json.dumps(login))
        self.assertNotIn("abc", json.dumps((await self.call("GET", "/api/state"))[1]))
        for body, expected in (({"credential": "nope"}, (400, "missing_sessionid")), ({"credential": "sessionid=expired"}, (400, "session_expired")),
                               ({"credential": ""}, (400, "missing_sessionid")), ({}, (400, "missing_sessionid"))):  # fmt: skip
            status, error = await self.call("PUT", "/api/logins/fake", body)
            self.assertEqual((status, error["error"], error["detail"]), (expected[0], "auth_invalid", expected[1]))
        self.assertEqual((await self.call("PUT", "/api/logins/other", {"credential": "sessionid=abc"}))[0], 404)
        self.assertEqual((await self.call("DELETE", "/api/logins/fake"))[0], 200)
        self.assertEqual((await self.call("GET", "/api/state"))[1]["logins"], {})

    async def test_notification_test_button(self):
        status, body = await self.call("POST", "/api/notifications/test", {})
        self.assertEqual((status, body["results"]), (200, {"telegram": "ok"}))

    async def test_recordings_are_listed_played_and_deleted(self):
        done = self.recording_file("streamer_2026-12-15_20-00-00.mp4", b"0123456789")
        busy = self.recording_file(f"streamer_2026-12-15_20-30-00{PARTIAL}")
        self.recording_file("notes.txt")
        self.recording_file("streamer_2026-12-15_19-00-00.mp4.part")
        status, listing = await self.call("GET", "/api/recordings")
        self.assertEqual({item["path"]: item["busy"] for item in listing["items"]}, {done: False, busy: True})
        item = next(item for item in listing["items"] if item["path"] == done)
        # The start comes from the name, read in the server's time zone, not the browser's.
        self.assertEqual((item["size"], item["started"]), (10, int(time.mktime((2026, 12, 15, 20, 0, 0, 0, 0, -1)))))

        async with self.client.get(f"/media/{done}", headers={"Range": "bytes=2-5"}) as response:
            self.assertEqual((response.status, await response.read()), (206, b"2345"))
            self.assertEqual(response.headers["Content-Type"], "video/mp4")
        async with self.client.get(f"/media/{busy}") as response:
            self.assertEqual(response.headers["Content-Type"], "video/mp2t")
        async with self.client.get(f"/media/{done}?download=1") as response:
            self.assertIn("attachment", response.headers["Content-Disposition"])

        status, result = await self.call(
            "POST", "/api/recordings/delete", {"paths": [done, busy, "Fake/streamer/notes.txt", "nope.mp4"]}
        )
        self.assertEqual((status, result["deleted"]), (200, 1))
        self.assertEqual(sorted(result["failed"]), sorted([busy, "Fake/streamer/notes.txt", "nope.mp4"]))
        self.assertEqual({item["path"] for item in (await self.call("GET", "/api/recordings"))[1]["items"]}, {busy})
        self.assertTrue((self.config.download_dir / "Fake/streamer/notes.txt").exists())

    async def test_media_cannot_escape_the_download_folder(self):
        secret = self.root / "secret.mp4"
        secret.write_bytes(b"private")
        (self.config.config_dir / "streamcap.json").write_text("{}")
        inside = self.recording_file("ok.mp4")
        (self.config.download_dir / "link.mp4").symlink_to(secret)
        for path in (
            "/media/../secret.mp4",
            "/media/%2e%2e/secret.mp4",
            "/media/Fake/../../secret.mp4",
            "/media/Fake/streamer/..%2f..%2f..%2fsecret.mp4",
            f"/media/{secret}",
            f"/media//{secret}",
            "/media/link.mp4",
            "/media/../config/streamcap.json",
            "/media/Fake/streamer",
            "/media/Fake/streamer/missing.mp4",
        ):
            with self.subTest(path):
                async with self.client.get(path) as response:
                    self.assertEqual(response.status, 404)
                    self.assertNotIn(b"private", await response.read())
        _, result = await self.call(
            "POST", "/api/recordings/delete", {"paths": ["../secret.mp4", str(secret), "link.mp4"]}
        )
        self.assertEqual(result["deleted"], 0)
        self.assertTrue(secret.exists())
        async with self.client.get(f"/media/{inside}") as response:
            self.assertEqual(response.status, 200)

    async def test_other_sites_cannot_drive_the_api(self):
        status, error = await self.call(
            "POST", "/api/channels", {"input": "streamer"}, headers={"Origin": "https://evil.example"}
        )
        self.assertEqual((status, error["error"]), (403, "cross_origin"))
        async with self.client.post("/api/channels", data={"input": "streamer"}) as response:  # what an HTML form sends
            self.assertEqual((response.status, (await response.json())["error"]), (415, "json_required"))
        async with self.client.post("/api/channels", data="{nope", headers=JSON) as response:
            self.assertEqual(response.status, 400)
        self.assertEqual(self.store.channels, {})
        origin = f"http://{self.client.host}:{self.client.port}"
        status, _ = await self.call("POST", "/api/channels", {"input": "streamer"}, headers={"Origin": origin})
        self.assertEqual(status, 201)

    async def test_without_a_password_only_local_names_are_served(self):
        # A web site that points its own name at this address must not get in (DNS rebinding).
        served = ("192.168.1.10:6006", "[fd00::1]:6006", "localhost:6006", "nas", "nas.local:6006",
                  "nas.tail1234.ts.net", "STREAMCAP.example.org:6006")  # fmt: skip
        for host in served:
            with self.subTest(host):
                self.assertEqual((await self.call("GET", "/api/state", headers={"Host": host}))[0], 200)
        for host in ("evil.example", "evil.example:6006", "streamcap.example.org.evil.example", "[nope"):
            with self.subTest(host):
                status, error = await self.call("GET", "/api/state", headers={"Host": host})
                self.assertEqual((status, error["error"]), (403, "host_not_allowed"))
                status, error = await self.call(
                    "PUT", "/api/settings", {"check_interval": 30}, headers={"Host": host, "Origin": f"http://{host}"}
                )
                self.assertEqual((status, error["error"]), (403, "host_not_allowed"))
        self.assertEqual(self.store.settings.check_interval, 60)

    async def test_unknown_api_paths_answer_in_json(self):
        status, error = await self.call("GET", "/api/nope")
        self.assertEqual((status, error["error"]), (404, "http_error"))

    @mock.patch("streamcap.web.server.HEARTBEAT", 0.2)
    async def test_events_start_with_a_snapshot_and_follow_changes(self):
        async with self.client.get("/api/events") as response:
            self.assertEqual(response.headers["Content-Type"], "text/event-stream")

            async def event() -> tuple[str, object]:
                kind = data = None
                while True:
                    line = (await asyncio.wait_for(response.content.readline(), 5)).decode().rstrip("\n")
                    if line.startswith("event: "):
                        kind = line[7:]
                    elif line.startswith("data: "):
                        data = json.loads(line[6:])
                    elif not line and kind:
                        return kind, data

            kind, state = await event()
            self.assertEqual((kind, state["channels"]), ("state", []))
            self.source.script = [live("fake://x")]
            _, channel = await self.call("POST", "/api/channels", {"input": "streamer"})
            seen = []
            while not seen or seen[-1][1].get("phase") != "recording" or not seen[-1][1].get("session"):
                seen.append(await event())
            self.assertEqual({kind for kind, _ in seen}, {"channel"})
            self.assertEqual(seen[-1][1]["session"]["size"], 1234)
            await self.call("DELETE", f"/api/channels/{channel['id']}")
            while (latest := await event())[0] != "remove":
                self.assertEqual(latest[0], "library")  # the interrupted recording left a file behind
            self.assertEqual(latest, ("remove", channel["id"]))
            self.assertEqual((await event())[0], "pulse")  # the heartbeat
        await until(lambda: not self.events._subscribers)  # a closed tab is forgotten at the next heartbeat


class PasswordTest(WebCase):
    password = "correct horse"

    async def test_everything_but_the_page_needs_the_password(self):
        async with self.client.get("/") as response:
            self.assertEqual(response.status, 200)
        inside = self.recording_file("ok.mp4")
        for method, path in (("GET", "/api/state"), ("GET", "/api/events"), ("GET", "/api/recordings"), ("GET", f"/media/{inside}"),
                             ("POST", "/api/channels"), ("PUT", "/api/settings")):  # fmt: skip
            with self.subTest(path):
                status, error = await self.call(method, path, {} if method != "GET" else None)
                self.assertEqual((status, error["error"]), (401, "login_required"))

        with mock.patch("streamcap.web.server.LOGIN_COOLDOWN", 0.3):
            status, error = await self.call("POST", "/api/login", {"password": "wrong"})
            self.assertEqual((status, error["error"]), (401, "wrong_password"))
        self.assertEqual((await self.call("GET", "/api/state"))[0], 401)
        # Guessing is not sped up by guessing in parallel: nothing is looked at for a moment.
        status, error = await self.call("POST", "/api/login", {"password": "correct horse"})
        self.assertEqual((status, error["error"]), (429, "too_many_attempts"))
        await asyncio.sleep(0.35)

        status, _ = await self.call("POST", "/api/login", {"password": "correct horse"})
        self.assertEqual(status, 200)
        cookie = next(iter(self.client.session.cookie_jar))
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Strict")
        self.assertNotIn("correct horse", cookie.value)
        self.assertEqual((await self.call("GET", "/api/state"))[0], 200)
        async with self.client.get(f"/media/{inside}") as response:
            self.assertEqual(response.status, 200)

    async def test_a_password_is_what_guards_a_public_name(self):
        status, error = await self.call("GET", "/api/state", headers={"Host": "recorder.example.com"})
        self.assertEqual((status, error["error"]), (401, "login_required"))
        status, error = await self.call("GET", "/api/state", headers={"Cookie": "streamcap_session=不是 ASCII"})
        self.assertEqual((status, error["error"]), (401, "login_required"))


if __name__ == "__main__":
    unittest.main()
