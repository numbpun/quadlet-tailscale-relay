import asyncio
import functools
import os
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


def run(fn):
    """Run an async test without pytest plugins."""
    @functools.wraps(fn)
    def wrapper(*a, **k):
        return asyncio.run(fn(*a, **k))
    return wrapper


def _ff(*args):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


@pytest.fixture(scope="session")
def media(tmp_path_factory):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not found")
    d = tmp_path_factory.mktemp("media")
    src = d / "src.mp4"
    _ff("-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25", "-f", "lavfi", "-i", "sine=frequency=440",
        "-t", "12", "-c:v", "libx264", "-g", "25", "-pix_fmt", "yuv420p", "-c:a", "aac", "-movflags", "+faststart", str(src))
    (d / "ts").mkdir()
    _ff("-i", str(src), "-c", "copy", "-f", "hls", "-hls_time", "4", "-hls_playlist_type", "vod",
        "-hls_segment_filename", str(d / "ts" / "s%d.ts"), str(d / "ts" / "media.m3u8"))
    (d / "fm").mkdir()
    _ff("-i", str(src), "-c", "copy", "-f", "hls", "-hls_time", "4", "-hls_playlist_type", "vod",
        "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init.mp4",
        "-hls_segment_filename", str(d / "fm" / "f%d.m4s"), str(d / "fm" / "media.m3u8"))
    # Separate video and audio playlists in fMP4, as the encrypted site uses.
    # "sa6": audio chunks of 6 s against 4 s video chunks (they do not line up).
    for name, m, secs in (("sv", "0:v", "4"), ("sa", "0:a", "4"), ("sa6", "0:a", "6")):
        (d / name).mkdir()
        _ff("-i", str(src), "-map", m, "-c", "copy", "-f", "hls", "-hls_time", secs, "-hls_playlist_type", "vod",
            "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init.mp4",
            "-hls_segment_filename", str(d / name / "p%d.m4s"), str(d / name / "media.m3u8"))
    (d / "enc").mkdir()
    key = os.urandom(16)
    (d / "enc" / "k.key").write_bytes(key)
    (d / "enc" / "k.info").write_text(f"KEYURI\n{d / 'enc' / 'k.key'}\n")
    _ff("-i", str(src), "-c", "copy", "-f", "hls", "-hls_time", "4", "-hls_playlist_type", "vod",
        "-hls_key_info_file", str(d / "enc" / "k.info"),
        "-hls_segment_filename", str(d / "enc" / "e%d.ts"), str(d / "enc" / "media.m3u8"))
    return d
