"""Everything that survives a restart, in one small JSON file."""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path

from .models import Channel, Login, Settings

log = logging.getLogger(__name__)

VERSION = 1
FILENAME = "streamcap.json"


class StoreError(Exception):
    pass


class Store:
    def __init__(self, directory: Path) -> None:
        self.path = directory / FILENAME
        self.settings = Settings()
        self.channels: dict[str, Channel] = {}
        self.logins: dict[str, Login] = {}

    def load(self) -> bool:
        """Read the file. Returns False when there is none yet."""
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return False
        try:
            self.restore(json.loads(text))
        except (ValueError, TypeError, AttributeError) as exc:
            # Never start from empty over a file we cannot read: the next save
            # would wipe the channel list.
            raise StoreError(f"{self.path} is not readable ({exc}); fix or move it away") from exc
        return True

    def restore(self, document: dict) -> None:
        self.settings = Settings.from_dict(document.get("settings"))
        channels = [Channel.from_dict(item) for item in document.get("channels") or []]
        self.channels = {channel.id: channel for channel in channels}
        self.logins = {key: Login.from_dict(item) for key, item in (document.get("logins") or {}).items()}

    def dump(self) -> dict:
        return {
            "version": VERSION,
            "settings": self.settings.to_dict(),
            "channels": [channel.to_dict() for channel in self.channels.values()],
            "logins": {key: vars(login).copy() for key, login in self.logins.items()},
        }

    def save(self) -> None:
        """Replace the file atomically; it holds a login, so keep it private."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.dump(), ensure_ascii=False, indent=2)
        descriptor, temporary = tempfile.mkstemp(dir=self.path.parent, prefix=f".{FILENAME}.")
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:  # mkstemp creates it 0600
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise
