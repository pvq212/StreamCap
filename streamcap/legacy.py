"""One-time import from StreamCap 1.x (``recordings.json`` and friends).

Runs only when there is no ``streamcap.json`` yet. The old files are read,
never modified, so going back to the old image stays possible.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from pathlib import Path

from .errors import SourceError
from .models import Channel, Login, Settings
from .sources.base import LiveSource
from .store import Store

log = logging.getLogger(__name__)


def _read(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def import_legacy(store: Store, directory: Path, sources: Mapping[str, LiveSource]) -> bool:
    """Fill ``store`` from 1.x files in ``directory``. Returns True if any were found."""
    recordings = _read(directory / "recordings.json")
    cookies = _read(directory / "cookies.json")
    settings = _read(directory / "user_settings.json")
    if recordings is None and cookies is None and settings is None:
        return False

    skipped = 0
    for item in recordings if isinstance(recordings, list) else []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "")
        match = next(((source, handle) for source in sources.values() if (handle := source.parse(url))), None)
        if match is None:
            skipped += 1  # another platform, which this version does not record
            continue
        source, handle = match
        if any(c.source == source.key and c.handle == handle for c in store.channels.values()):
            continue
        channel = Channel(
            source=source.key,
            handle=handle,
            nickname=str(item.get("streamer_name") or ""),
            enabled=bool(item.get("monitor_status", True)),
        )
        store.channels[channel.id] = channel

    for key, source in sources.items():
        cookie = cookies.get(key) if isinstance(cookies, dict) else None
        if isinstance(cookie, str) and cookie.strip():
            try:
                store.logins[key] = Login(credential=source.normalize_credential(cookie))
            except SourceError:
                log.warning("legacy %s login is not usable, skipped", key)

    if isinstance(settings, dict):
        imported: dict = {}
        if settings.get("enable_proxy") and str(settings.get("proxy_address") or "").startswith("http://"):
            imported["proxy"] = settings["proxy_address"]
        if settings.get("telegram_enabled"):
            imported["telegram_token"] = settings.get("telegram_api_token")
            imported["telegram_chat_id"] = settings.get("telegram_chat_id")
        if settings.get("ntfy_enabled"):
            imported["ntfy_url"] = settings.get("ntfy_server_url")
        imported["notify_start"] = bool(settings.get("stream_start_notification_enabled"))
        imported["notify_end"] = bool(settings.get("stream_end_notification_enabled"))
        store.settings = Settings.from_dict(imported)

    log.info(
        "imported from StreamCap 1.x: %d channel(s), %d login(s), %d unsupported entr(ies) skipped",
        len(store.channels),
        len(store.logins),
        skipped,
    )
    return True
