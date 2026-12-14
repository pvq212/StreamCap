"""TikTok LIVE.

Everything here uses three public JSON endpoints that answer without a login:

* ``api-live/user/room``  handle -> profile, live flag, room id and streams
* ``webcast/room/info``   room id -> streams (used with a login for rooms that
                          withhold them from anonymous viewers)
* ``passport/web/account/info``  validates a pasted session cookie

The live page itself (``tiktok.com/@user/live``) sits behind a bot wall and is
deliberately not used.
"""

from __future__ import annotations

import json
import re
import urllib.parse
from dataclasses import replace

from ..errors import AuthInvalid, Blocked, NotFound, Unavailable
from ..http import Http
from ..models import Account, LiveStatus, Profile, StreamVariant
from .base import LiveSource

ROOM_URL = "https://www.tiktok.com/api-live/user/room"
ROOM_INFO_URL = "https://webcast.tiktok.com/webcast/room/info/"
ACCOUNT_URL = "https://www.tiktok.com/passport/web/account/info/"

USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 13; SM-G981B) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/145.0.0.0 Mobile Safari/537.36"
)

STATUS_LIVE = 2
CODE_USER_NOT_FOUND = 19881007
CODE_SESSION_EXPIRED = 13

_HANDLE = re.compile(r"[a-z0-9_.]{2,24}")
_PROFILE_URL = re.compile(r"(?:https?://)?(?:www\.|m\.)?tiktok\.com/@([^/?#\s]+)", re.IGNORECASE)
_SHORT_URL = re.compile(
    r"(?:https?://)?(?:(?:vm|vt)\.tiktok\.com/[\w-]+|(?:www\.)?tiktok\.com/t/[\w-]+)/?", re.IGNORECASE
)
_SESSION_ID = re.compile(r"[0-9a-f]{32}")
_COOKIE_UNSAFE = re.compile(r"[\x00-\x20\x7f;,]")


def parse_handle(text: str) -> str | None:
    """``some.name``, ``@some.name`` and any tiktok.com/@some.name link all name one handle."""
    text = text.strip()
    match = _PROFILE_URL.match(text)
    candidate = urllib.parse.unquote(match.group(1) if match else text.removeprefix("@")).lower()
    if _HANDLE.fullmatch(candidate) and not candidate.endswith("."):
        return candidate
    return None


def parse_variants(stream_data: str) -> list[StreamVariant]:
    """Decode TikTok's ``stream_data`` blob (JSON inside JSON) into renditions."""
    try:
        renditions = json.loads(stream_data).get("data") or {}
    except (json.JSONDecodeError, AttributeError):
        return []
    variants = []
    for quality, entry in renditions.items():
        main = (entry or {}).get("main") or {}
        try:
            params = json.loads(main.get("sdk_params") or "{}")
            bitrate = int(params.get("vbitrate") or 0)
            width, height = (int(side) for side in str(params.get("resolution") or "").split("x"))
        except (json.JSONDecodeError, TypeError, ValueError):
            continue  # audio-only renditions carry no resolution
        flv, hls = main.get("flv") or None, main.get("hls") or None
        if bitrate <= 0 or not (flv or hls):
            continue
        variants.append(
            StreamVariant(
                quality=str(quality),
                codec="h265" if "265" in str(params.get("VCodec", "")).lower() else "h264",
                bitrate=bitrate,
                width=width,
                height=height,
                flv=flv,
                hls=hls,
            )
        )
    return variants


def _room_variants(room: dict) -> tuple[StreamVariant, ...]:
    found: list[StreamVariant] = []
    for key in ("streamData", "hevcStreamData"):
        blob = ((room.get(key) or {}).get("pull_data") or {}).get("stream_data")
        if blob:
            found.extend(parse_variants(blob))
    return tuple(found)


def parse_room(payload: dict) -> LiveStatus:
    """Interpret an ``api-live/user/room`` response."""
    code = payload.get("statusCode")
    if code == CODE_USER_NOT_FOUND:
        raise NotFound()
    data = payload.get("data")
    if code != 0 or not isinstance(data, dict) or not isinstance(data.get("user"), dict):
        raise Unavailable(f"unexpected response (statusCode={code}, {str(payload.get('message'))[:60]})")

    user, room = data["user"], data.get("liveRoom") or {}
    profile = Profile(
        user_id=str(user.get("id") or ""),
        handle=str(user.get("uniqueId") or "").lower(),
        nickname=str(user.get("nickname") or ""),
        avatar=str(user.get("avatarThumb") or ""),
    )
    if user.get("status") != STATUS_LIVE:
        return LiveStatus(profile=profile, live=False)

    variants = _room_variants(room)
    blocked = ""
    if not variants:
        if room.get("liveSubOnly"):
            blocked = "subscribers_only"
        elif (room.get("paidEvent") or {}).get("paid_type"):
            blocked = "paid_event"
        else:
            blocked = "login_required"
    return LiveStatus(
        profile=profile,
        live=True,
        room_id=str(user.get("roomId") or ""),
        title=str(room.get("title") or ""),
        started_at=int(room.get("startTime") or 0),
        variants=variants,
        blocked=blocked,
    )


def parse_room_info(payload: dict) -> tuple[StreamVariant, ...]:
    """Streams from a ``webcast/room/info`` response; empty when withheld."""
    if payload.get("status_code") != 0:
        return ()
    stream = ((payload.get("data") or {}).get("stream_url")) or {}
    blob = ((stream.get("live_core_sdk_data") or {}).get("pull_data") or {}).get("stream_data")
    return tuple(parse_variants(blob)) if blob else ()


def normalize_cookie(text: str) -> str:
    """Accept a Cookie header, a bare sessionid, a JSON export or a cookies.txt file."""
    text = text.strip()
    pairs: dict[str, str] = {}
    if text[:1] in "[{":
        try:
            exported = json.loads(text)
        except json.JSONDecodeError as exc:
            raise AuthInvalid("unreadable_cookie") from exc
        items = exported.get("cookies", []) if isinstance(exported, dict) else exported
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict) and "tiktok" in str(item.get("domain", "tiktok")):
                pairs[str(item.get("name", ""))] = str(item.get("value", ""))
    elif "\t" in text:
        for line in text.splitlines():
            columns = line.removeprefix("#HttpOnly_").split("\t")
            if len(columns) >= 7 and not columns[0].startswith("#") and "tiktok" in columns[0]:
                pairs[columns[5]] = columns[6]
    elif _SESSION_ID.fullmatch(text):
        pairs["sessionid"] = text
    else:
        for part in re.sub(r"^cookie:\s*", "", text, flags=re.IGNORECASE).split(";"):
            name, separator, value = part.partition("=")
            if separator:
                pairs[name.strip()] = value.strip()

    clean = {
        name: value
        for name, value in pairs.items()
        if name and value and not _COOKIE_UNSAFE.search(name) and not _COOKIE_UNSAFE.search(value)
    }
    if not clean.get("sessionid"):
        raise AuthInvalid("missing_sessionid")
    return "; ".join(f"{name}={value}" for name, value in clean.items())


def cookie_expiry(cookie: str) -> int:
    """Unix time the session ends, read from ``sid_guard`` (0 if unknown)."""
    match = re.search(r"(?:^|;\s*)sid_guard=([^;]+)", cookie)
    if not match:
        return 0
    parts = urllib.parse.unquote(match.group(1)).split("|")
    try:
        return int(parts[1]) + int(parts[2])
    except (IndexError, ValueError):
        return 0


class TikTok(LiveSource):
    key = "tiktok"
    name = "TikTok"

    def __init__(self, http: Http) -> None:
        self._http = http

    def parse(self, text: str) -> str | None:
        return parse_handle(text)

    async def expand(self, text: str) -> str | None:
        text = text.strip()
        for _ in range(3):  # short links may hop more than once
            if not _SHORT_URL.fullmatch(text):
                break
            url = text if text.lower().startswith("http") else f"https://{text}"
            reply = await self._http.get(url, headers={"user-agent": USER_AGENT}, follow=False)
            text = reply.headers.get("Location", "")
        return parse_handle(text)

    def url(self, handle: str) -> str:
        return f"https://www.tiktok.com/@{handle}/live"

    def stream_user_agent(self) -> str:
        return USER_AGENT

    async def status(self, handle: str, credential: str = "") -> LiveStatus:
        status = parse_room(await self._room(handle))
        if status.live and not status.variants and credential:
            status = await self._status_with_login(status, handle, credential)
        return status

    async def _status_with_login(self, anonymous: LiveStatus, handle: str, credential: str) -> LiveStatus:
        """Retry a withheld room as the logged-in account. Never makes things worse."""
        try:
            status = parse_room(await self._room(handle, credential))
            if status.recordable or not status.live:
                return status
            info = await self._call(ROOM_INFO_URL, {"aid": "1988", "room_id": status.room_id}, credential)
            variants = parse_room_info(info)
        except (Unavailable, Blocked, NotFound):
            return anonymous
        return replace(status, variants=variants, blocked="") if variants else status

    def normalize_credential(self, text: str) -> str:
        return normalize_cookie(text)

    async def account(self, credential: str) -> Account:
        params = {"aid": "1459", "app_language": "en", "app_name": "tiktok_web"}
        payload = await self._call(ACCOUNT_URL, params, credential)
        data = payload.get("data") or {}
        if payload.get("message") != "success" or not data.get("username"):
            expired = data.get("error_code") == CODE_SESSION_EXPIRED
            raise AuthInvalid("session_expired" if expired else "session_rejected")
        return Account(
            username=str(data["username"]),
            nickname=str(data.get("screen_name") or ""),
            expires_at=cookie_expiry(credential),
        )

    async def _room(self, handle: str, credential: str = "") -> dict:
        params = {
            "aid": "1988",
            "app_language": "en",
            "os": "android",
            "referer": "https://www.tiktok.com/",
            "sourceType": "54",
            "uniqueId": handle,
        }
        return await self._call(ROOM_URL, params, credential)

    async def _call(self, url: str, params: dict[str, str], credential: str = "") -> dict:
        headers = {"user-agent": USER_AGENT, "referer": "https://www.tiktok.com/", "accept": "application/json"}
        if credential:
            headers["cookie"] = credential
        reply = await self._http.get(url, params=params, headers=headers)
        if reply.status in (403, 429):
            raise Blocked(f"HTTP {reply.status}")
        if reply.status != 200:
            raise Unavailable(f"HTTP {reply.status}")
        try:
            payload = json.loads(reply.text)
        except json.JSONDecodeError as exc:
            # A 200 that is not JSON is the bot wall or a captcha page.
            raise Blocked("non-JSON response") from exc
        if not isinstance(payload, dict):
            raise Unavailable("unexpected response shape")
        return payload
