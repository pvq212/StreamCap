import unittest

from streamcap.models import StreamVariant
from streamcap.selection import rank


def v(quality: str, codec: str, short_side: int, bitrate: int, flv: bool = True, hls: bool = True) -> StreamVariant:
    """A portrait rendition, the way phones stream: 720 means 720x1280."""
    name = f"{codec}-{quality}"
    urls = (f"{name}.flv" if flv else None, f"{name}.m3u8" if hls else None)
    return StreamVariant(quality, codec, bitrate, short_side, short_side * 16 // 9, *urls)


LADDER = [
    v("ld", "h265", 360, 400_000),
    v("hd", "h264", 720, 2_000_000),
    v("sd", "h264", 540, 1_000_000),
    v("origin", "h265", 1080, 3_000_000),
    v("hd", "h265", 720, 1_400_000),
]


class RankTest(unittest.TestCase):
    def urls(self, variants=LADDER, **options) -> list[str]:
        return [pick.url for pick in rank(variants, **options)]

    def test_preferred_codec_first_then_sharpest(self):
        self.assertEqual(self.urls(codec="h264")[:4], ["h264-hd.flv", "h264-hd.m3u8", "h264-sd.flv", "h264-sd.m3u8"])
        self.assertEqual(self.urls(codec="h265")[:2], ["h265-origin.m3u8", "h265-origin.flv"])

    def test_other_codec_is_the_fallback(self):
        self.assertEqual(self.urls(codec="h264")[4], "h265-origin.m3u8")
        self.assertEqual(self.urls([LADDER[0]], codec="h264"), ["h265-ld.m3u8", "h265-ld.flv"])

    def test_cap_keeps_to_the_limit_when_it_can(self):
        self.assertEqual(self.urls(codec="h265", max_resolution=720)[0], "h265-hd.m3u8")
        self.assertEqual(self.urls(codec="h264", max_resolution=600)[0], "h264-sd.flv")
        # Nothing fits under 240: take the smallest there is rather than nothing.
        self.assertEqual(self.urls(codec="h265", max_resolution=240)[0], "h265-ld.m3u8")

    def test_origin_beats_a_transcode_of_the_same_size(self):
        same = [v("hd", "h265", 864, 1_350_000), v("origin", "h265", 864, 1_278_000), v("sd", "h265", 864, 800_000)]
        self.assertEqual([p.variant.quality for p in rank(same, codec="h265")][::2], ["origin", "hd", "sd"])

    def test_missing_urls_are_skipped(self):
        self.assertEqual(self.urls([v("hd", "h264", 720, 1, hls=False)]), ["h264-hd.flv"])
        self.assertEqual(self.urls([v("hd", "h264", 720, 1, flv=False, hls=False)]), [])
        self.assertEqual(self.urls([]), [])


if __name__ == "__main__":
    unittest.main()
