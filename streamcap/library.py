"""The recordings on disk. Every path that comes from a browser is confined here."""

from __future__ import annotations

import os
import re
import time
from pathlib import Path

from .recorder import PARTIAL

MEDIA = (".mp4", ".ts", ".mkv", ".flv", ".mov", ".m4a", ".mp3")
# <handle>_<local time>[_<n>].<ext>, as the recorder and the postprocessor name files.
_STAMP = re.compile(r"_(\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d)(?:_[1-9]\d?)?\.[a-z0-9.]+$")


class Library:
    def __init__(self, root: Path) -> None:
        self._root = root

    def scan(self) -> list[dict]:
        """Every media file under the download folder. Blocking."""
        items = []
        for directory, _, names in os.walk(self._root):
            for name in names:
                if not name.lower().endswith(MEDIA):
                    continue
                path = Path(directory, name)
                try:
                    info = path.stat()
                except OSError:
                    continue
                items.append(
                    {
                        "path": path.relative_to(self._root).as_posix(),
                        "size": info.st_size,
                        "modified": int(info.st_mtime),
                        "started": _started(name),
                        "busy": name.endswith(PARTIAL),  # still being written or converted
                    }
                )
        items.sort(key=lambda item: item["modified"], reverse=True)
        return items

    def resolve(self, relative: str) -> Path:
        """The file a browser-supplied path names. ``LookupError`` unless it is one of ours."""
        root = self._root.resolve()
        try:
            path = (root / relative).resolve()
        except (OSError, ValueError) as exc:
            raise LookupError(relative) from exc
        if not path.is_relative_to(root) or not path.name.lower().endswith(MEDIA) or not path.is_file():
            raise LookupError(relative)
        return path

    def delete(self, relative: str) -> None:
        path = self.resolve(relative)
        if path.name.endswith(PARTIAL):
            raise LookupError(relative)  # the recorder owns it
        path.unlink()


def _started(name: str) -> int | None:
    """When the recording in a file of ours began, going by its name. The name is in local time."""
    match = _STAMP.search(name.lower())
    if not match:
        return None
    try:
        return int(time.mktime(time.strptime(match[1], "%Y-%m-%d_%H-%M-%S")))
    except (ValueError, OverflowError):
        return None
