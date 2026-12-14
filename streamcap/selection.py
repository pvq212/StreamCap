"""Decide which rendition to record, and in what order to try the rest."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from .models import StreamVariant


@dataclass(frozen=True)
class Pick:
    variant: StreamVariant
    url: str


def rank(variants: Iterable[StreamVariant], *, codec: str = "h264", max_resolution: int = 0) -> list[Pick]:
    """Every usable stream URL, best first.

    The preferred codec wins over resolution, so that "h264" keeps producing
    files that play everywhere even when a sharper H.265 rendition exists.
    Within a codec the sharpest rendition under the cap comes first; anything
    over the cap is a last resort, smallest first. The untranscoded "origin"
    rendition beats a transcode of the same size.
    """

    def order(variant: StreamVariant) -> tuple:
        over = bool(max_resolution) and variant.resolution > max_resolution
        size = variant.resolution if over else -variant.resolution
        return (variant.codec != codec, over, size, variant.quality != "origin", -variant.bitrate)

    picks = []
    for variant in sorted(variants, key=order):
        # ffmpeg reads H.264 from FLV with the least delay, but only reads
        # TikTok's H.265 reliably from HLS.
        urls = (variant.flv, variant.hls) if variant.codec == "h264" else (variant.hls, variant.flv)
        picks.extend(Pick(variant, url) for url in urls if url)
    return picks
