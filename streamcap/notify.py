"""Optional push notifications (Telegram, ntfy). Never in the way of recording."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from urllib.parse import urlsplit

from .errors import SourceError
from .http import Http
from .models import Settings

log = logging.getLogger(__name__)


class Notifier:
    def __init__(self, http: Http, settings: Callable[[], Settings]) -> None:
        self._http = http
        self._settings = settings
        self._tasks: set[asyncio.Task] = set()

    def send(self, title: str, body: str = "") -> None:
        """Fire and forget."""
        task = asyncio.create_task(self.deliver(title, body))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def deliver(self, title: str, body: str = "") -> dict[str, str]:
        """Send to every configured target. Returns ``{target: "ok" | reason}``."""
        settings = self._settings()
        requests: dict[str, tuple[str, dict]] = {}
        results: dict[str, str] = {}
        if settings.telegram_token and settings.telegram_chat_id:
            requests["telegram"] = (
                f"https://api.telegram.org/bot{settings.telegram_token}/sendMessage",
                {"chat_id": settings.telegram_chat_id, "text": f"{title}\n{body}".strip()},
            )
        if settings.ntfy_url:
            # ntfy takes JSON at the server root, with the topic in the body.
            target = urlsplit(settings.ntfy_url)
            topic = target.path.strip("/")
            if target.scheme in ("http", "https") and target.netloc and topic and "/" not in topic:
                requests["ntfy"] = (
                    f"{target.scheme}://{target.netloc}/",
                    {"topic": topic, "title": title, "message": body or title},
                )
            else:
                results["ntfy"] = "invalid_url"

        for name, (url, payload) in requests.items():
            try:
                status = await self._http.post_json(url, payload)
                results[name] = "ok" if status < 300 else f"http_{status}"
            except SourceError as exc:
                results[name] = exc.code
            if results[name] != "ok":
                log.warning("%s notification failed: %s", name, results[name])  # never log the URL: it holds the token
        return results
