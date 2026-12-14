"""TikTok parsing and lookups, against hand-built responses shaped like the real ones."""

import json
import unittest

from streamcap.errors import AuthInvalid, Blocked, NotFound, Unavailable
from streamcap.http import Reply
from streamcap.sources.tiktok import (
    TikTok,
    cookie_expiry,
    normalize_cookie,
    parse_handle,
    parse_room,
    parse_room_info,
    parse_variants,
)

from .helpers import FakeHttp

SESSION = "0123456789abcdef0123456789abcdef"


def stream_data(*renditions: tuple[str, str, str, int]) -> str:
    """TikTok's JSON-in-JSON stream list. A rendition is (quality, codec, "WxH", bitrate)."""
    return json.dumps(
        {
            "common": {},
            "data": {
                quality: {
                    "main": {
                        "flv": f"https://pull.example.invalid/{codec}/{quality}.flv?expire=1&sign=x",
                        "hls": f"https://pull.example.invalid/{codec}/{quality}.m3u8?expire=1&sign=x" if rate else "",
                        "sdk_params": json.dumps({"VCodec": codec, "resolution": size, "vbitrate": rate}),
                    }
                }
                for quality, codec, size, rate in renditions
            },
        }
    )


H264 = stream_data(("hd", "h264", "720x1280", 2_000_000), ("ao", "h264", "", 0))
HEVC = stream_data(("origin", "h265", "1080x1920", 3_000_000), ("sd", "h265", "540x960", 800_000))


def room(status: int = 2, h264: str = H264, hevc: str = HEVC, **live_room) -> dict:
    return {
        "statusCode": 0,
        "message": "",
        "data": {
            "user": {
                "id": "6900000000000000001",
                "uniqueId": "Some.Streamer",
                "nickname": "Some Streamer",
                "avatarThumb": "https://img.example.invalid/a.jpeg",
                "roomId": "7400000000000000001" if status == 2 else "",
                "status": status,
            },
            "liveRoom": {
                "title": "hello",
                "startTime": 1765700000,
                "liveSubOnly": 0,
                "paidEvent": {"paid_type": 0},
                "streamData": {"pull_data": {"stream_data": h264}, "push_data": {"stream_data": ""}},
                "hevcStreamData": {"pull_data": {"stream_data": hevc}, "push_data": {"stream_data": ""}},
                **live_room,
            },
        },
    }


NOT_FOUND = {"statusCode": 19881007, "message": "user_not_found", "data": {}}
ROOM_INFO = {"status_code": 0, "data": {"stream_url": {"live_core_sdk_data": {"pull_data": {"stream_data": H264}}}}}


class HandleTest(unittest.TestCase):
    def test_every_way_of_naming_a_channel(self):
        for text in (
            "some.streamer",
            "@some.streamer",
            "  @Some.Streamer  ",
            "https://www.tiktok.com/@some.streamer",
            "https://www.tiktok.com/@some.streamer/live",
            "https://www.tiktok.com/@some.streamer/live?enter_from=x#y",
            "tiktok.com/@Some.Streamer",
            "https://m.tiktok.com/@some.streamer/video/123",
        ):
            with self.subTest(text):
                self.assertEqual(parse_handle(text), "some.streamer")

    def test_rejects_what_cannot_be_a_handle(self):
        for text in ("", "@", "a", "two words", "ends.with.dot.", "x" * 25, "naïve", "a/b", "https://example.com/@someone",
                     "https://vm.tiktok.com/ZSabc/", "<script>"):  # fmt: skip
            with self.subTest(text):
                self.assertIsNone(parse_handle(text))


class StreamsTest(unittest.TestCase):
    def test_reads_renditions_and_skips_audio_only(self):
        variants = parse_variants(H264)
        self.assertEqual([v.quality for v in variants], ["hd"])
        hd = variants[0]
        self.assertEqual(
            (hd.codec, hd.width, hd.height, hd.bitrate, hd.resolution), ("h264", 720, 1280, 2_000_000, 720)
        )
        self.assertTrue(hd.flv.endswith(".flv?expire=1&sign=x") and hd.hls)

    def test_garbage_is_no_streams(self):
        for blob in ("", "not json", "[]", '{"data": null}', '{"data": {"hd": {"main": {"sdk_params": "{"}}}}'):
            with self.subTest(blob):
                self.assertEqual(parse_variants(blob), [])

    def test_live_room(self):
        status = parse_room(room())
        self.assertTrue(status.live and status.recordable)
        self.assertEqual(status.profile.handle, "some.streamer")
        self.assertEqual((status.profile.user_id, status.room_id), ("6900000000000000001", "7400000000000000001"))
        self.assertEqual((status.title, status.started_at, status.blocked), ("hello", 1765700000, ""))
        self.assertEqual(
            {(v.codec, v.quality) for v in status.variants}, {("h264", "hd"), ("h265", "origin"), ("h265", "sd")}
        )

    def test_offline_room(self):
        status = parse_room(room(status=4))
        self.assertFalse(status.live or status.recordable)
        self.assertEqual(status.profile.nickname, "Some Streamer")

    def test_unknown_user(self):
        with self.assertRaises(NotFound):
            parse_room(NOT_FOUND)

    def test_unexpected_answers_are_transient(self):
        for payload in (
            {},
            {"statusCode": 10000, "message": "busy"},
            {"statusCode": 0, "data": {}},
            {"statusCode": 0, "data": []},
        ):
            with self.subTest(payload), self.assertRaises(Unavailable):
                parse_room(payload)

    def test_live_but_withheld(self):
        cases = {
            "subscribers_only": {"liveSubOnly": 1},
            "paid_event": {"paidEvent": {"paid_type": 1}},
            "login_required": {},
        }
        for reason, extra in cases.items():
            with self.subTest(reason):
                status = parse_room(room(h264="", hevc="", **extra))
                self.assertTrue(status.live)
                self.assertFalse(status.recordable)
                self.assertEqual(status.blocked, reason)

    def test_room_info(self):
        self.assertEqual([v.quality for v in parse_room_info(ROOM_INFO)], ["hd"])
        self.assertEqual(parse_room_info({"status_code": 10011, "data": {}}), ())
        self.assertEqual(parse_room_info({"status_code": 0, "data": {"stream_url": {}}}), ())


class CookieTest(unittest.TestCase):
    def test_accepted_formats(self):
        netscape = (
            "# Netscape HTTP Cookie File\n"
            f"#HttpOnly_.tiktok.com\tTRUE\t/\tTRUE\t1790000000\tsessionid\t{SESSION}\n"
            ".tiktok.com\tTRUE\t/\tFALSE\t1790000000\ttt-target-idc\talisg\n"
            ".example.com\tTRUE\t/\tFALSE\t1790000000\tother\tnope\n"
        )
        exported = json.dumps(
            [
                {"domain": ".tiktok.com", "name": "sessionid", "value": SESSION},
                {"domain": ".tiktok.com", "name": "tt-target-idc", "value": "alisg"},
                {"domain": ".example.com", "name": "other", "value": "nope"},
            ]
        )
        expected = f"sessionid={SESSION}; tt-target-idc=alisg"
        for name, text in {
            "header": f"sessionid={SESSION}; tt-target-idc=alisg",
            "header with name": f"Cookie: sessionid={SESSION};tt-target-idc=alisg;",
            "json list": exported,
            "json object": json.dumps({"url": "https://www.tiktok.com", "cookies": json.loads(exported)}),
            "cookies.txt": netscape,
        }.items():
            with self.subTest(name):
                self.assertEqual(normalize_cookie(text), expected)
        self.assertEqual(normalize_cookie(f"  {SESSION}\n"), f"sessionid={SESSION}")

    def test_rejects_what_has_no_session(self):
        for text in ("", "hello", "msToken=abc; tt_webid=1", "[]", "{broken", '{"cookies": "x"}', "sessionid="):
            with self.subTest(text), self.assertRaises(AuthInvalid):
                normalize_cookie(text)

    def test_never_lets_a_header_break_out(self):
        cookie = normalize_cookie(
            json.dumps([{"name": "sessionid", "value": SESSION}, {"name": "evil", "value": "a\r\nX-Injected: 1"}])
        )
        self.assertEqual(cookie, f"sessionid={SESSION}")

    def test_expiry_comes_from_sid_guard(self):
        self.assertEqual(
            cookie_expiry(f"sessionid={SESSION}; sid_guard={SESSION}%7C1700000000%7C15552000%7CMon"), 1715552000
        )
        self.assertEqual(cookie_expiry(f"sessionid={SESSION}"), 0)
        self.assertEqual(cookie_expiry("sid_guard=broken"), 0)


class LookupTest(unittest.IsolatedAsyncioTestCase):
    async def test_public_room_is_looked_up_without_the_login(self):
        http = FakeHttp({"api-live/user/room": room()})
        status = await TikTok(http).status("some.streamer", credential=f"sessionid={SESSION}")
        self.assertTrue(status.recordable)
        self.assertEqual(len(http.requests), 1)
        self.assertEqual(http.requests[0]["params"]["uniqueId"], "some.streamer")
        self.assertNotIn("cookie", http.requests[0]["headers"])

    async def test_withheld_room_is_retried_as_the_logged_in_account(self):
        withheld = room(h264="", hevc="")
        http = FakeHttp({"api-live/user/room": [withheld, withheld], "webcast/room/info": ROOM_INFO})
        status = await TikTok(http).status("some.streamer", credential=f"sessionid={SESSION}")
        self.assertTrue(status.recordable)
        self.assertEqual(status.blocked, "")
        self.assertEqual([("cookie" in r["headers"]) for r in http.requests], [False, True, True])
        self.assertEqual(http.requests[2]["params"]["room_id"], "7400000000000000001")

    async def test_withheld_room_stays_blocked_without_a_login(self):
        http = FakeHttp({"api-live/user/room": room(h264="", hevc="", liveSubOnly=1)})
        status = await TikTok(http).status("some.streamer")
        self.assertEqual((status.live, status.recordable, status.blocked), (True, False, "subscribers_only"))
        self.assertEqual(len(http.requests), 1)

    async def test_a_failing_login_never_makes_things_worse(self):
        withheld = room(h264="", hevc="")
        http = FakeHttp({"api-live/user/room": [withheld, Reply(403, "", {})]})
        status = await TikTok(http).status("some.streamer", credential=f"sessionid={SESSION}")
        self.assertEqual((status.live, status.blocked), (True, "login_required"))

    async def test_refusals_and_outages(self):
        for reply, error in (
            (Reply(403, "", {}), Blocked),
            (Reply(429, "", {}), Blocked),
            (Reply(200, "<html>Please wait...</html>", {}), Blocked),
            (Reply(502, "", {}), Unavailable),
            (Reply(200, "[]", {}), Unavailable),
            (NOT_FOUND, NotFound),
        ):
            with self.subTest(reply), self.assertRaises(error):
                await TikTok(FakeHttp({"api-live/user/room": reply})).status("some.streamer")

    async def test_short_links_are_followed(self):
        http = FakeHttp(
            {
                "vm.tiktok.com/ZSabc": Reply(301, "", {"Location": "https://www.tiktok.com/t/ZSxyz/"}),
                "tiktok.com/t/ZSxyz": Reply(302, "", {"Location": "https://www.tiktok.com/@some.streamer/live?_r=1"}),
            }
        )
        source = TikTok(http)
        self.assertEqual(await source.expand("https://vm.tiktok.com/ZSabc/"), "some.streamer")
        self.assertEqual(await source.expand("@Some.Streamer"), "some.streamer")
        self.assertIsNone(await source.expand("not a handle"))
        self.assertEqual(len(http.requests), 2)

    async def test_account_check(self):
        good = {"message": "success", "data": {"username": "me", "screen_name": "Me"}}
        account = await TikTok(FakeHttp({"passport/web/account/info": good})).account(
            f"sessionid={SESSION}; sid_guard={SESSION}%7C1700000000%7C100%7Cx"
        )
        self.assertEqual((account.username, account.nickname, account.expires_at), ("me", "Me", 1700000100))

        expired = {"message": "error", "data": {"error_code": 13, "description": "session_expired"}}
        with self.assertRaises(AuthInvalid) as caught:
            await TikTok(FakeHttp({"passport/web/account/info": expired})).account(f"sessionid={SESSION}")
        self.assertEqual(str(caught.exception), "session_expired")


if __name__ == "__main__":
    unittest.main()
