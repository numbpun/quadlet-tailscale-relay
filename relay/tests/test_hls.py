import pytest

from sendtv import hls

MASTER = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=640x360
low/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080,CODECS="avc1.640028,mp4a.40.2"
https://cdn2.example.com/hi/index.m3u8?t=abc
#EXT-X-STREAM-INF:BANDWIDTH=2500000,RESOLUTION=1280x720
mid/index.m3u8
"""


class Reg:
    def __init__(self):
        self.refs = []

    def __call__(self, ref):
        if ref not in self.refs:
            self.refs.append(ref)
        return self.refs.index(ref)


def test_best_variant_is_highest_bandwidth_with_absolute_url():
    vs = hls.parse_master(MASTER, "https://cdn.example.com/v/master.m3u8")
    assert [v.url for v in vs][0] == "https://cdn.example.com/v/low/index.m3u8"
    assert hls.best_variant(vs).url == "https://cdn2.example.com/hi/index.m3u8?t=abc"


def test_rewrite_ts_playlist_with_key():
    text = """#EXTM3U
#EXT-X-TARGETDURATION:6
#EXT-X-KEY:METHOD=AES-128,URI="/keys/k1",IV=0x00000000000000000000000000000001
#EXTINF:6.0,
seg0.ts
#EXTINF:6.0,
seg1.ts?x=1
#EXT-X-KEY:METHOD=NONE
#EXTINF:4.0,
https://other.example.com/seg2.png
#EXT-X-ENDLIST
"""
    reg = Reg()
    out = hls.rewrite_media(text, "https://cdn.example.com/a/b/index.m3u8", reg)
    assert 'URI="key/0.bin"' in out and "IV=0x" in out
    assert "seg/1.ts" in out and "seg/2.ts" in out and "seg/3.ts" in out
    assert "example.com" not in out
    assert reg.refs[0] == hls.Ref("key", "https://cdn.example.com/keys/k1")
    assert reg.refs[1] == hls.Ref("seg", "https://cdn.example.com/a/b/seg0.ts", encrypted=True)
    assert reg.refs[3] == hls.Ref("seg", "https://other.example.com/seg2.png", encrypted=False)
    info = hls.media_info(text)
    assert info.duration == 16.0 and info.ended and info.encrypted and not info.fmp4


def test_rewrite_fmp4_drops_map_and_uses_fseg():
    text = """#EXTM3U
#EXT-X-VERSION:7
#EXT-X-MAP:URI="init.mp4"
#EXTINF:4.0,
f0.m4s
#EXTINF:4.0,
f1.m4s
#EXT-X-ENDLIST
"""
    reg = Reg()
    out = hls.rewrite_media(text, "https://c.example.com/v/index.m3u8", reg)
    assert "EXT-X-MAP" not in out
    assert "fseg/1.ts" in out and "fseg/2.ts" in out
    assert reg.refs[0].kind == "map" and reg.refs[1].map_id == 0


def test_byterange_offsets_follow_on():
    text = """#EXTM3U
#EXTINF:4,
#EXT-X-BYTERANGE:1000@0
all.ts
#EXTINF:4,
#EXT-X-BYTERANGE:500
all.ts
"""
    reg = Reg()
    out = hls.rewrite_media(text, "https://c.example.com/index.m3u8", reg)
    assert "BYTERANGE" not in out
    assert reg.refs[0].byterange == (1000, 0) and reg.refs[1].byterange == (500, 1000)


def test_sample_aes_is_unsupported():
    text = '#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://x"\n#EXTINF:4,\na.ts\n'
    with pytest.raises(hls.Unsupported):
        hls.rewrite_media(text, "https://c.example.com/i.m3u8", Reg())


def test_strip_fake_png_header():
    ts = bytes([0x47] + [0] * 187) * 5
    fake = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100 + ts
    assert hls.strip_fake_header(fake) == ts
    assert hls.strip_fake_header(ts) == ts


def test_missing_target_duration_is_added():
    reg = Reg()
    out = hls.rewrite_media("#EXTM3U\n#EXTINF:4.2,\na.ts\n#EXTINF:6.5,\nb.ts\n#EXT-X-ENDLIST\n", "https://c.example.com/i.m3u8", reg)
    assert out.splitlines()[:2] == ["#EXTM3U", "#EXT-X-TARGETDURATION:7"]
