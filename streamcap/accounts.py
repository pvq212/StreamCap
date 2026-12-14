"""Optional logins, one per source.

Recording works without one. A login only matters for broadcasts the source
hides from anonymous viewers, so it is stored, checked now and then, and handed
to the source only on request.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping

from .errors import AuthInvalid, SourceError
from .events import Events
from .models import Login
from .notify import Notifier
from .sources.base import LiveSource
from .store import Store

log = logging.getLogger(__name__)

RECHECK_EVERY = 6 * 3600
WARN_BEFORE = 7 * 86400  # start warning this long before a login expires
WARN_EVERY = 3 * 86400


class Accounts:
    def __init__(self, store: Store, sources: Mapping[str, LiveSource], events: Events, notifier: Notifier) -> None:
        self._store = store
        self._sources = sources
        self._events = events
        self._notifier = notifier
        self._task: asyncio.Task | None = None
        self._warned: dict[str, float] = {}

    def credential(self, source: str) -> str:
        login = self._store.logins.get(source)
        return login.credential if login and login.valid else ""

    def public(self) -> dict[str, dict]:
        return {key: login.public() for key, login in self._store.logins.items()}

    async def login(self, source: str, pasted: str) -> Login:
        """Validate what the user pasted and store it. Raises ``SourceError``."""
        handler = self._sources[source]
        credential = handler.normalize_credential(pasted)
        account = await handler.account(credential)
        login = Login(
            credential=credential,
            username=account.username,
            nickname=account.nickname,
            expires_at=account.expires_at,
            checked_at=int(time.time()),
        )
        self._store.logins[source] = login
        self._store.save()
        self._warned.pop(source, None)
        self._events.publish("logins", self.public())
        return login

    def logout(self, source: str) -> None:
        if self._store.logins.pop(source, None) is not None:
            self._store.save()
            self._events.publish("logins", self.public())

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _run(self) -> None:
        while True:
            for source in tuple(self._store.logins):
                try:
                    await self.verify(source)
                except Exception:
                    log.exception("could not verify the %s login", source)
            await asyncio.sleep(RECHECK_EVERY)

    async def verify(self, source: str) -> None:
        """Re-check a stored login and warn when it is gone or about to expire."""
        login, handler = self._store.logins.get(source), self._sources.get(source)
        if login is None or handler is None:
            return
        was_valid = login.valid
        try:
            account = await handler.account(login.credential)
        except AuthInvalid:
            login.valid = False
        except SourceError:
            return  # the source is unreachable; that says nothing about the login
        else:
            login.valid = True
            login.username, login.nickname = account.username, account.nickname
            login.expires_at = account.expires_at
        login.checked_at = int(time.time())
        self._store.save()
        self._events.publish("logins", self.public())

        if not self._store.settings.notify_issues:
            return
        if was_valid and not login.valid:
            self._notifier.send(
                f"{handler.name} 登入已失效", "需要登入才看得到的直播暫時無法錄影，請到設定頁重新登入。"
            )
        elif login.valid and 0 < login.expires_at - time.time() < WARN_BEFORE:
            if time.monotonic() - self._warned.get(source, float("-inf")) > WARN_EVERY:
                self._warned[source] = time.monotonic()
                days = max(0, int((login.expires_at - time.time()) // 86400))
                self._notifier.send(f"{handler.name} 登入快到期", f"還剩 {days} 天，請到設定頁重新登入。")
