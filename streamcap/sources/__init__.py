"""Registry of live sources. Add a platform by adding it to ``build_sources``."""

from __future__ import annotations

from ..http import Http
from .base import LiveSource
from .tiktok import TikTok

__all__ = ["LiveSource", "build_sources"]


def build_sources(http: Http) -> dict[str, LiveSource]:
    sources: list[LiveSource] = [TikTok(http)]
    return {source.key: source for source in sources}
