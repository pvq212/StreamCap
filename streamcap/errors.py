"""What can go wrong when talking to a live source.

``code`` is a stable, UI-facing reason; the message adds detail.
"""

from __future__ import annotations


class SourceError(Exception):
    """Base class of everything a source may raise."""

    code = "source_error"

    def __init__(self, message: str = "") -> None:
        super().__init__(message or self.code)


class NotFound(SourceError):
    """The channel does not exist (deleted, banned, or renamed)."""

    code = "not_found"


class Blocked(SourceError):
    """The source refused us (rate limit, bot wall, region). Back off."""

    code = "blocked"


class Unavailable(SourceError):
    """A transient failure: network error, 5xx, or an unreadable response."""

    code = "unavailable"


class AuthInvalid(SourceError):
    """The stored credential is missing, expired or rejected."""

    code = "auth_invalid"
