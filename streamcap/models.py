"""Plain data shared by the sources, the recorder and the web layer."""

from __future__ import annotations

import secrets
import time
from dataclasses import asdict, dataclass, field, fields


@dataclass(frozen=True)
class StreamVariant:
    """One playable rendition of a live stream."""

    quality: str
    codec: str  # "h264" or "h265"
    bitrate: int  # bits per second
    width: int
    height: int
    flv: str | None = None
    hls: str | None = None

    @property
    def resolution(self) -> int:
        """The "p" number people use: the short side of the frame."""
        return min(self.width, self.height)


@dataclass(frozen=True)
class Profile:
    """Who a channel belongs to, as the source reports it."""

    user_id: str
    handle: str
    nickname: str
    avatar: str = ""


@dataclass(frozen=True)
class LiveStatus:
    """The answer to "is this channel live, and can it be recorded?"."""

    profile: Profile
    live: bool
    room_id: str = ""
    title: str = ""
    started_at: int = 0
    variants: tuple[StreamVariant, ...] = ()
    # Set when the channel is live but the streams are withheld:
    # "login_required", "subscribers_only" or "paid_event".
    blocked: str = ""

    @property
    def recordable(self) -> bool:
        return self.live and bool(self.variants)


@dataclass(frozen=True)
class Account:
    """The logged-in account behind a stored credential."""

    username: str
    nickname: str = ""
    expires_at: int = 0


@dataclass
class Login:
    """A stored credential for one source, and what we last learned about it. Persisted."""

    credential: str
    username: str = ""
    nickname: str = ""
    expires_at: int = 0  # 0 = unknown
    checked_at: int = 0
    valid: bool = True

    def public(self) -> dict:
        """Everything except the credential itself; safe to send to the browser."""
        return {name: value for name, value in asdict(self).items() if name != "credential"}

    @classmethod
    def from_dict(cls, data: dict) -> Login:
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass
class Channel:
    """A streamer the user asked us to watch. Persisted."""

    source: str
    handle: str
    id: str = field(default_factory=lambda: secrets.token_hex(6))
    user_id: str = ""
    nickname: str = ""
    enabled: bool = True
    added_at: int = field(default_factory=lambda: int(time.time()))
    last_live_at: int = 0

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> Channel:
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


def _clamp(value: object, default: float, low: float, high: float) -> float:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    if number != number:  # NaN
        return default
    return min(max(number, low), high)


@dataclass
class Settings:
    """User-tunable behaviour. Every field is validated on the way in."""

    check_interval: int = 60  # seconds between live checks of one channel
    max_resolution: int = 0  # 0 = best available, otherwise e.g. 720
    codec: str = "h264"  # "h264" (plays everywhere) or "h265"
    segment_minutes: int = 30  # 0 = one file per uninterrupted capture
    output_format: str = "mp4"  # "mp4" (remuxed from TS when a file closes) or "ts"
    keep_ts: bool = False  # keep the TS next to the remuxed MP4
    min_free_gb: float = 2.0  # stop recording below this much free disk
    proxy: str = ""  # optional HTTP proxy for the source API and the stream pull
    notify_start: bool = False
    notify_end: bool = False
    notify_issues: bool = True  # login expiring, disk full, channel gone
    telegram_token: str = ""
    telegram_chat_id: str = ""
    ntfy_url: str = ""

    @classmethod
    def from_dict(cls, data: dict | None) -> Settings:
        data = data or {}
        base = cls()

        def text(key: str) -> str:
            value = data.get(key, getattr(base, key))
            return value.strip() if isinstance(value, str) else getattr(base, key)

        def choice(key: str, allowed: tuple[str, ...]) -> str:
            value = text(key).lower()
            return value if value in allowed else getattr(base, key)

        return cls(
            check_interval=int(_clamp(data.get("check_interval"), base.check_interval, 20, 3600)),
            max_resolution=int(_clamp(data.get("max_resolution"), base.max_resolution, 0, 4320)),
            codec=choice("codec", ("h264", "h265")),
            segment_minutes=int(_clamp(data.get("segment_minutes"), base.segment_minutes, 0, 720)),
            output_format=choice("output_format", ("mp4", "ts")),
            keep_ts=bool(data.get("keep_ts", base.keep_ts)),
            min_free_gb=round(_clamp(data.get("min_free_gb"), base.min_free_gb, 0, 10000), 2),
            proxy=text("proxy"),
            notify_start=bool(data.get("notify_start", base.notify_start)),
            notify_end=bool(data.get("notify_end", base.notify_end)),
            notify_issues=bool(data.get("notify_issues", base.notify_issues)),
            telegram_token=text("telegram_token"),
            telegram_chat_id=text("telegram_chat_id"),
            ntfy_url=text("ntfy_url"),
        )

    def to_dict(self) -> dict:
        return asdict(self)
