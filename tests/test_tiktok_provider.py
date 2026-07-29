# ruff: noqa: PT009, PT027

import unittest
from unittest.mock import AsyncMock

import httpx

from app.core.platforms.tiktok_provider import (
    AntiBotChallengeError,
    AuthenticationRequiredError,
    ProviderUnavailableError,
    ResponseParseError,
    StableTikTokLiveStream,
    parse_tiktok_web_html,
)

LIVE_URL = "https://www.tiktok.com/@demo/live"


class TikTokHtmlParserTests(unittest.TestCase):
    def test_parses_sigi_state(self):
        html = '<script id="SIGI_STATE" type="application/json">{"LiveRoom": {}}</script>'

        data = parse_tiktok_web_html(html, LIVE_URL)

        self.assertEqual(data["LiveRoom"], {})
        self.assertEqual(data["live_url"], LIVE_URL)

    def test_classifies_waf_and_unknown_schema(self):
        with self.assertRaises(AntiBotChallengeError):
            parse_tiktok_web_html("<html>SlardarWAF</html>", LIVE_URL)

        with self.assertRaises(ResponseParseError):
            parse_tiktok_web_html("<html>maintenance</html>", LIVE_URL)


class TikTokFallbackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        StableTikTokLiveStream.web_circuit.reset()

    def tearDown(self):
        StableTikTokLiveStream.web_circuit.reset()

    async def test_waf_falls_back_and_opens_shared_circuit(self):
        client = StableTikTokLiveStream(web_cooldown_seconds=1800)
        client.fetch_web_stream_data = AsyncMock(
            side_effect=AntiBotChallengeError("challenge")
        )
        client.fetch_app_stream_data = AsyncMock(return_value={"data": {}, "live_url": LIVE_URL})

        first = await client.fetch_stream_data(LIVE_URL)
        second = await client.fetch_stream_data(LIVE_URL)

        self.assertEqual(first, second)
        self.assertTrue(client.web_circuit.is_open())
        client.fetch_web_stream_data.assert_awaited_once()
        self.assertEqual(client.fetch_app_stream_data.await_count, 2)

    async def test_web_403_is_classified_as_challenge(self):
        client = StableTikTokLiveStream()
        http_client = AsyncMock()
        http_client.get.return_value = httpx.Response(
            403,
            request=httpx.Request("GET", LIVE_URL),
        )
        client._get_http_client = AsyncMock(return_value=http_client)

        with self.assertRaises(AntiBotChallengeError):
            await client.fetch_web_stream_data(LIVE_URL)

    async def test_both_providers_failed_is_explicit(self):
        client = StableTikTokLiveStream()
        client.fetch_web_stream_data = AsyncMock(
            side_effect=ResponseParseError("schema changed")
        )
        client.fetch_app_stream_data = AsyncMock(
            side_effect=ResponseParseError("schema changed")
        )

        with self.assertRaises(ProviderUnavailableError):
            await client.fetch_stream_data(LIVE_URL)

    async def test_offline_response_keeps_anchor_name(self):
        client = StableTikTokLiveStream()

        stream_data = await client.fetch_stream_url({"live_url": LIVE_URL})

        self.assertEqual(stream_data.anchor_name, "demo")
        self.assertFalse(stream_data.is_live)
        self.assertEqual(stream_data.platform, "TikTok")

    async def test_age_restricted_live_room_is_explicit(self):
        client = StableTikTokLiveStream()
        restricted_data = {
            "live_url": LIVE_URL,
            "data": {
                "user": {"nickname": "Demo", "uniqueId": "demo", "status": 2},
                "liveRoom": {"title": "Live"},
            },
        }

        with self.assertRaises(AuthenticationRequiredError):
            await client.fetch_stream_url(restricted_data)


if __name__ == "__main__":
    unittest.main()
