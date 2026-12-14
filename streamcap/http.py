"""One shared outbound HTTP client.

Sources talk to their platform through this so that timeouts, the optional
proxy and the "never leak cookies between requests" rule live in one place.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass

import aiohttp

from .errors import Unavailable


@dataclass(frozen=True)
class Reply:
    status: int
    text: str
    headers: Mapping[str, str]


class Http:
    def __init__(self, proxy: Callable[[], str] = lambda: "") -> None:
        self._proxy = proxy
        self._session: aiohttp.ClientSession | None = None

    async def start(self) -> None:
        self._session = aiohttp.ClientSession(
            # Requests are anonymous unless a caller passes a Cookie header.
            cookie_jar=aiohttp.DummyCookieJar(),
            timeout=aiohttp.ClientTimeout(total=20, connect=10),
            connector=aiohttp.TCPConnector(limit=8, ttl_dns_cache=300),
        )

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def get(
        self,
        url: str,
        *,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        follow: bool = True,
    ) -> Reply:
        """GET with one retry on transport failure. Raises ``Unavailable``."""
        if self._session is None:
            raise Unavailable("http client is not started")
        last: Exception | None = None
        for attempt in range(2):
            try:
                async with self._session.get(
                    url, params=params, headers=headers, allow_redirects=follow, proxy=self._proxy() or None
                ) as response:
                    return Reply(response.status, await response.text(errors="replace"), response.headers.copy())
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last = exc
                if attempt == 0:
                    await asyncio.sleep(1)
        raise Unavailable(f"network error: {type(last).__name__}")

    async def post_json(self, url: str, payload: dict) -> int:
        """Fire a small JSON POST (notifications). Returns the HTTP status."""
        if self._session is None:
            raise Unavailable("http client is not started")
        try:
            async with self._session.post(url, json=payload, proxy=self._proxy() or None) as response:
                await response.read()
                return response.status
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise Unavailable(f"network error: {type(exc).__name__}") from exc
