"""Process configuration. All of it comes from the environment."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Config:
    config_dir: Path
    download_dir: Path
    log_dir: Path
    host: str = "0.0.0.0"
    port: int = 6006
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"
    password: str = ""  # empty = the web UI is open to whoever can reach it
    hosts: frozenset[str] = frozenset()  # extra names the web UI may be opened under without a password

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> Config:
        def directory(name: str, default: str) -> Path:
            return Path(env.get(name) or default).expanduser().resolve()

        return cls(
            config_dir=directory("STREAMCAP_CONFIG_DIR", "config"),
            download_dir=directory("STREAMCAP_DOWNLOAD_DIR", "downloads"),
            log_dir=directory("STREAMCAP_LOG_DIR", "logs"),
            host=env.get("HOST") or cls.host,
            port=int(env.get("PORT") or cls.port),
            ffmpeg=env.get("STREAMCAP_FFMPEG") or cls.ffmpeg,
            ffprobe=env.get("STREAMCAP_FFPROBE") or cls.ffprobe,
            password=env.get("STREAMCAP_PASSWORD") or "",
            hosts=frozenset(
                name.strip().lower() for name in (env.get("STREAMCAP_HOSTS") or "").split(",") if name.strip()
            ),
        )
