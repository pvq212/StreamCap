"""The contract every live source implements.

A source turns something a person types (an id, an @handle, a link) into a
channel, and answers one question about it: is it live, and where are the
streams? Everything else in StreamCap (polling, recording, the web UI) is
written against this interface, so adding a platform means adding one module
here and registering it in ``sources/__init__.py``.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import ClassVar

from ..errors import AuthInvalid
from ..models import Account, LiveStatus


class LiveSource(ABC):
    key: ClassVar[str]  # short id used in storage and URLs, e.g. "tiktok"
    name: ClassVar[str]  # display name, also the download folder name

    @abstractmethod
    def parse(self, text: str) -> str | None:
        """Return the channel handle named by ``text``, or None if it is not ours."""

    async def expand(self, text: str) -> str | None:
        """Like ``parse``, but may hit the network (e.g. to follow a short link)."""
        return self.parse(text)

    @abstractmethod
    def url(self, handle: str) -> str:
        """The public page of a channel, for linking from the UI."""

    @abstractmethod
    async def status(self, handle: str, credential: str = "") -> LiveStatus:
        """Look the channel up.

        Implementations query anonymously and use ``credential`` only when the
        anonymous answer says the streams are withheld. Raises ``SourceError``.
        """

    def normalize_credential(self, text: str) -> str:
        """Turn whatever the user pasted into the stored credential form."""
        raise AuthInvalid("this source does not support logging in")

    async def account(self, credential: str) -> Account:
        """Validate a credential and describe the account behind it."""
        raise AuthInvalid("this source does not support logging in")

    def stream_user_agent(self) -> str:
        """User-Agent to present when pulling the media stream."""
        return "Mozilla/5.0"
