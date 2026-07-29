from __future__ import annotations

import asyncio
import json
import re
import time
import urllib.parse
from typing import Literal, cast

import httpx
import streamget

from ...utils.logger import logger

TikTokFetchMode = Literal["auto", "web", "app"]

WAF_MARKERS = (
    "SlardarWAF",
    "tiktok_web_login_static",
)
REGION_BLOCK_MARKER = "We regret to inform you that we have discontinued operating TikTok"
SIGI_STATE_PATTERN = re.compile(
    r'<script[^>]+id=["\']SIGI_STATE["\'][^>]*>(.*?)</script>',
    re.DOTALL,
)
LIVE_URL_PATTERN = re.compile(
    r"^https://(?:www\.)?tiktok\.com/@(?P<uid>[^/?#]+)/live/?(?:[?#].*)?$",
    re.IGNORECASE,
)
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


class StreamGetError(Exception):
    """Base exception for the TikTok provider integration."""


class NetworkRequestError(StreamGetError):
    """A DNS, connect, TLS, timeout, or transport operation failed."""


class ProviderResponseError(StreamGetError):
    """A provider returned a retryable or unsuccessful HTTP response."""


class ResponseParseError(StreamGetError):
    """A provider responded, but its response schema was unexpected."""


class AntiBotChallengeError(StreamGetError):
    """TikTok returned a WAF, browser verification, or regional block page."""


class AuthenticationRequiredError(StreamGetError):
    """TikTok requires an authenticated/age-confirmed session for this room."""


class ProviderUnavailableError(StreamGetError):
    """Every currently available TikTok provider failed."""


def parse_tiktok_web_html(html: str, live_url: str) -> dict:
    """Classify and parse TikTok web HTML without performing network I/O."""
    if not html:
        raise ResponseParseError("TikTok returned an empty HTML response")

    marker = next((item for item in WAF_MARKERS if item in html), None)
    if marker:
        raise AntiBotChallengeError(f"TikTok returned a browser verification page ({marker})")

    if REGION_BLOCK_MARKER in html:
        raise AntiBotChallengeError("TikTok is unavailable from this region")

    match = SIGI_STATE_PATTERN.search(html)
    if not match:
        raise ResponseParseError("TikTok HTML does not contain SIGI_STATE")

    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise ResponseParseError("TikTok SIGI_STATE is not valid JSON") from exc

    if not isinstance(data, dict):
        raise ResponseParseError("TikTok SIGI_STATE returned a non-object response")

    data["live_url"] = live_url
    return data


def normalize_fetch_mode(value: object) -> TikTokFetchMode:
    mode = str(value or "auto").lower()
    if mode not in {"auto", "web", "app"}:
        logger.warning("Invalid tiktok_fetch_mode; falling back to auto")
        return "auto"
    return cast(TikTokFetchMode, mode)


def bounded_int(value: object, default: int, minimum: int, maximum: int, setting_name: str) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        logger.warning(f"Invalid {setting_name}; using default={default}")
        return default
    if not minimum <= parsed <= maximum:
        logger.warning(f"Out-of-range {setting_name}; using default={default}")
        return default
    return parsed


class ProviderCircuit:
    def __init__(self, cooldown_seconds: float = 1800) -> None:
        self.cooldown_seconds = cooldown_seconds
        self._blocked_until = 0.0

    def configure(self, cooldown_seconds: float) -> None:
        self.cooldown_seconds = cooldown_seconds

    def is_open(self) -> bool:
        return time.monotonic() < self._blocked_until

    def trip(self) -> None:
        self._blocked_until = time.monotonic() + self.cooldown_seconds

    def reset(self) -> None:
        self._blocked_until = 0.0


class StableTikTokLiveStream(streamget.TikTokLiveStream):
    """TikTok Web/App providers with response classification and failover."""

    # TikTok WAF state generally follows the process/client egress, not a room.
    web_circuit = ProviderCircuit()

    def __init__(
        self,
        proxy_addr: str | None = None,
        cookies: str | None = None,
        is_hevc: bool | None = False,
        web_cooldown_seconds: int = 1800,
    ) -> None:
        super().__init__(proxy_addr=proxy_addr, cookies=cookies, is_hevc=is_hevc)
        self.mobile_headers = self._get_mobile_headers()
        self.web_circuit.configure(web_cooldown_seconds)
        self._http_client: httpx.AsyncClient | None = None
        self._client_loop: asyncio.AbstractEventLoop | None = None

    @staticmethod
    def _uid_from_url(url: str) -> str:
        match = LIVE_URL_PATTERN.match(url)
        if not match:
            raise ValueError("TikTok live URL must use https://www.tiktok.com/@user/live")
        return match.group("uid")

    async def _get_http_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if self._http_client is not None and self._client_loop is loop and not self._http_client.is_closed:
            return self._http_client

        if self._http_client is not None and not self._http_client.is_closed:
            await self._http_client.aclose()

        proxy = self.proxy_addr
        if proxy and not proxy.startswith(("http://", "https://")):
            proxy = f"http://{proxy}"

        self._http_client = httpx.AsyncClient(
            proxy=proxy,
            timeout=httpx.Timeout(connect=10.0, read=20.0, write=10.0, pool=5.0),
            limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
            follow_redirects=True,
            max_redirects=5,
            http2=False,
        )
        self._client_loop = loop
        return self._http_client

    async def aclose(self) -> None:
        if self._http_client is not None and not self._http_client.is_closed:
            await self._http_client.aclose()

    @staticmethod
    def _retry_delay(response: httpx.Response, attempt: int) -> float:
        if response.status_code == 429:
            retry_after = response.headers.get("retry-after")
            if retry_after:
                try:
                    return min(max(float(retry_after), 0.0), 30.0)
                except ValueError:
                    pass
        return min(2**attempt, 5.0)

    async def _request_text(self, provider: str, url: str, headers: dict) -> str:
        client = await self._get_http_client()
        started = time.monotonic()
        response: httpx.Response | None = None

        for attempt in range(2):
            try:
                response = await client.get(url, headers=headers)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt == 0:
                    await asyncio.sleep(1)
                    continue
                logger.warning(
                    "TikTok provider request: provider={} outcome=network_error duration_ms={}",
                    provider,
                    round((time.monotonic() - started) * 1000),
                )
                raise NetworkRequestError(f"TikTok {provider} provider transport failure") from exc

            if response.status_code in RETRYABLE_STATUS_CODES and attempt == 0:
                await asyncio.sleep(self._retry_delay(response, attempt))
                continue
            break

        if response is None:
            raise NetworkRequestError(f"TikTok {provider} provider did not return a response")

        duration_ms = round((time.monotonic() - started) * 1000)
        response_size = len(response.content)
        if response.status_code >= 400:
            logger.warning(
                "TikTok provider request: provider={} outcome=http_error status={} duration_ms={} response_bytes={}",
                provider,
                response.status_code,
                duration_ms,
                response_size,
            )
            if provider == "web" and response.status_code == 403:
                raise AntiBotChallengeError("TikTok Web provider returned HTTP 403")
            raise ProviderResponseError(
                f"TikTok {provider} provider returned HTTP {response.status_code}"
            )

        logger.info(
            "TikTok provider request: provider={} outcome=success status={} duration_ms={} response_bytes={}",
            provider,
            response.status_code,
            duration_ms,
            response_size,
        )
        return response.text

    async def fetch_web_stream_data(self, url: str, process_data: bool = True) -> dict:
        self._uid_from_url(url)
        html = await self._request_text("web", url, self.pc_headers)
        return parse_tiktok_web_html(html, url)

    async def fetch_app_stream_data(self, url: str, process_data: bool = True) -> dict:
        uid = self._uid_from_url(url)
        params = {
            "aid": "1988",
            "app_language": "en",
            "os": "android",
            "referer": "https://www.tiktok.com/",
            "sourceType": "54",
            "uniqueId": uid,
        }
        api_url = "https://www.tiktok.com/api-live/user/room?" + urllib.parse.urlencode(params)
        raw_data = await self._request_text("app", api_url, self.mobile_headers)

        try:
            data = json.loads(raw_data)
        except json.JSONDecodeError as exc:
            raise ResponseParseError("TikTok App API returned invalid JSON") from exc

        if not isinstance(data, dict):
            raise ResponseParseError("TikTok App API returned a non-object response")

        data["live_url"] = url
        return data

    async def fetch_stream_data(self, url: str, mode: TikTokFetchMode = "auto") -> dict:
        self._uid_from_url(url)
        mode = normalize_fetch_mode(mode)

        if mode == "web":
            return await self.fetch_web_stream_data(url)
        if mode == "app":
            return await self.fetch_app_stream_data(url)

        if self.web_circuit.is_open():
            logger.info(
                "TikTok provider selection: provider=app fallback_used=true circuit_open=true"
            )
            try:
                return await self.fetch_app_stream_data(url)
            except Exception as app_error:
                raise ProviderUnavailableError(
                    f"TikTok App provider failed while Web circuit is open ({type(app_error).__name__})"
                ) from app_error

        web_error_name = "unknown"
        try:
            data = await self.fetch_web_stream_data(url)
            self.web_circuit.reset()
            return data
        except AntiBotChallengeError as web_error:
            web_error_name = type(web_error).__name__
            self.web_circuit.trip()
            logger.warning(
                "TikTok provider selection: provider=web outcome=challenge fallback_used=true circuit_open=true"
            )
        except (NetworkRequestError, ProviderResponseError, ResponseParseError) as web_error:
            web_error_name = type(web_error).__name__
            logger.warning(
                "TikTok provider selection: provider=web outcome={} fallback_used=true circuit_open=false",
                web_error_name,
            )

        try:
            return await self.fetch_app_stream_data(url)
        except Exception as app_error:
            raise ProviderUnavailableError(
                "TikTok Web and App providers both failed "
                f"({web_error_name}, {type(app_error).__name__})"
            ) from app_error

    async def fetch_stream_url(
        self,
        json_data: dict,
        video_quality: str | int | None = None,
        is_hevc: bool | None = False,
    ):
        """Keep offline rooms as valid StreamData and classify schema errors."""
        try:
            stream_data = await super().fetch_stream_url(json_data, video_quality, is_hevc)
        except (KeyError, IndexError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ResponseParseError("TikTok stream data schema is unsupported") from exc
        except Exception as exc:
            if "Log in to confirm your age" in str(exc):
                raise AuthenticationRequiredError(
                    "TikTok requires an authenticated age-confirmed session for this live room"
                ) from exc
            raise ResponseParseError("TikTok stream data could not be parsed") from exc

        if not stream_data.anchor_name:
            live_url = json_data.get("live_url", "") if isinstance(json_data, dict) else ""
            match = LIVE_URL_PATTERN.match(live_url)
            if match:
                stream_data.anchor_name = match.group("uid")
                stream_data.platform = stream_data.platform or "TikTok"
                stream_data.is_live = False
                stream_data.live_url = live_url
        return stream_data
