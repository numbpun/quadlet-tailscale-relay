"""HLS playlist parsing and rewriting. Pure functions, no network."""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Callable, Optional
from urllib.parse import urljoin

_ATTR = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')


def parse_attrs(text: str) -> dict[str, str]:
    return {k: v[1:-1] if v.startswith('"') else v for k, v in _ATTR.findall(text)}


def is_playlist(text: str) -> bool:
    return text.lstrip("\ufeff \r\n\t").startswith("#EXTM3U")


def is_master(text: str) -> bool:
    return "#EXT-X-STREAM-INF" in text


@dataclass
class Variant:
    url: str
    bandwidth: int
    resolution: str
    audio_group: Optional[str]


def parse_master(text: str, base: str) -> list[Variant]:
    out: list[Variant] = []
    pending: Optional[dict[str, str]] = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#EXT-X-STREAM-INF:"):
            pending = parse_attrs(line.split(":", 1)[1])
        elif line and not line.startswith("#") and pending is not None:
            bw = pending.get("BANDWIDTH") or pending.get("AVERAGE-BANDWIDTH") or "0"
            out.append(
                Variant(
                    url=urljoin(base, line),
                    bandwidth=int(bw) if bw.isdigit() else 0,
                    resolution=pending.get("RESOLUTION", ""),
                    audio_group=pending.get("AUDIO"),
                )
            )
            pending = None
    return out


def best_variant(variants: list[Variant]) -> Variant:
    def height(v: Variant) -> int:
        m = re.match(r"\d+x(\d+)", v.resolution)
        return int(m.group(1)) if m else 0

    # The TU8300 is a 4K set but most sources top out at 1080p. Prefer the
    # highest bandwidth, then height.
    return max(variants, key=lambda v: (v.bandwidth, height(v)))


@dataclass
class MediaInfo:
    duration: float
    ended: bool
    fmp4: bool
    segments: int
    encrypted: bool


def media_info(text: str) -> MediaInfo:
    dur = 0.0
    segs = 0
    encrypted = False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#EXTINF:"):
            try:
                dur += float(line[8:].split(",", 1)[0])
            except ValueError:
                pass
            segs += 1
        elif line.startswith("#EXT-X-KEY:"):
            if parse_attrs(line[11:]).get("METHOD", "NONE") != "NONE":
                encrypted = True
    return MediaInfo(
        duration=dur,
        ended="#EXT-X-ENDLIST" in text,
        fmp4="#EXT-X-MAP" in text,
        segments=segs,
        encrypted=encrypted,
    )


@dataclass(frozen=True)
class Ref:
    """One upstream resource that the TV will ask the relay for."""

    kind: str  # "seg" (TS passthrough), "fseg" (fMP4 to TS), "mseg" (video+audio to TS), "key", "map"
    url: str
    byterange: Optional[tuple[int, int]] = None  # (length, offset)
    map_id: Optional[int] = None  # for "fseg"/"mseg": id of the video init segment
    encrypted: bool = False
    audio: tuple = ()  # for "mseg": audio Refs (kind "aseg") that start in this video segment
    audio_map: Optional[int] = None  # for "mseg": id of the audio init segment
    duration: float = 0.0  # for "mseg": video duration; 0 means "to the end"


class Unsupported(ValueError):
    pass


def _byterange(spec: str, last_end: dict[str, int], url: str) -> tuple[int, int]:
    length, _, off = spec.partition("@")
    offset = int(off) if off else last_end.get(url, 0)
    last_end[url] = offset + int(length)
    return int(length), offset


PATHS = {"seg": "seg/{}.ts", "fseg": "fseg/{}.ts", "mseg": "mseg/{}.ts", "key": "key/{}.bin"}


def rewrite_media(text: str, base: str, register: Callable[[Ref], int]) -> str:
    """Return a playlist where each URI is a relative relay path.

    register() stores a Ref and returns its id. Paths are relative to the
    playlist URL, for example "seg/12.ts".

    fMP4 playlists are rewritten into TS playlists: EXT-X-MAP lines go away and
    each segment becomes an "fseg" Ref that the relay remuxes with its map.
    """
    out: list[str] = []
    map_id: Optional[int] = None
    encrypted = False
    pending_range: Optional[str] = None
    last_end: dict[str, int] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-MAP:"):
            attrs = parse_attrs(line[11:])
            url = urljoin(base, attrs["URI"])
            br = None
            if "BYTERANGE" in attrs:
                br = _byterange(attrs["BYTERANGE"], {}, url)
            map_id = register(Ref("map", url, br))
            continue
        if line.startswith("#EXT-X-KEY:"):
            attrs = parse_attrs(line[11:])
            method = attrs.get("METHOD", "NONE")
            if method == "NONE":
                encrypted = False
                out.append(line)
                continue
            if method != "AES-128":
                raise Unsupported(f"encryption {method} is not supported")
            if map_id is not None:
                raise Unsupported("encrypted fMP4 HLS is not supported")
            encrypted = True
            key_path = PATHS["key"].format(register(Ref("key", urljoin(base, attrs["URI"]))))
            line = re.sub(r'URI="[^"]*"', f'URI="{key_path}"', line)
            out.append(line)
            continue
        if line.startswith("#EXT-X-BYTERANGE:"):
            pending_range = line[17:]
            continue
        if line.startswith("#"):
            out.append(line)
            continue
        url = urljoin(base, line)
        br = _byterange(pending_range, last_end, url) if pending_range else None
        pending_range = None
        if map_id is not None:
            ref = Ref("fseg", url, br, map_id=map_id)
        else:
            ref = Ref("seg", url, br, encrypted=encrypted)
        out.append(PATHS[ref.kind].format(register(ref)))
    if not any(l.startswith("#EXT-X-TARGETDURATION") for l in out):
        # Required by the HLS spec; ffmpeg refuses playlists without it.
        longest = max((float(l[8:].split(",", 1)[0] or 0) for l in out if l.startswith("#EXTINF:")), default=10.0)
        at = 1 if out and out[0].startswith("#EXTM3U") else 0
        out.insert(at, f"#EXT-X-TARGETDURATION:{math.ceil(longest)}")
    return "\n".join(out) + "\n"


def strip_fake_header(data: bytes) -> bytes:
    """Some hosts put an image header in front of TS segments. Drop it.

    A TS stream has a 0x47 sync byte every 188 bytes. Find the first offset with
    three sync bytes in a row and cut the bytes before it.
    """
    if len(data) >= 377 and data[0] == 0x47 and data[188] == 0x47:
        return data
    limit = min(len(data) - 377, 65536)
    for i in range(max(limit, 0)):
        if data[i] == 0x47 and data[i + 188] == 0x47 and data[i + 376] == 0x47:
            return data[i:]
    return data


@dataclass
class Seg:
    url: str
    duration: float
    byterange: Optional[tuple[int, int]]
    map: Optional[tuple[str, Optional[tuple[int, int]]]]  # (url, byterange) of the init segment


_HEADER_TAGS = ("#EXT-X-VERSION", "#EXT-X-MEDIA-SEQUENCE", "#EXT-X-PLAYLIST-TYPE", "#EXT-X-INDEPENDENT-SEGMENTS")


def parse_media(text: str, base: str) -> tuple[list[str], list[Seg], bool]:
    """Parse a media playlist into (header tags, segments, ended). No encryption allowed."""
    headers: list[str] = []
    segs: list[Seg] = []
    cur_map = None
    pending_range: Optional[str] = None
    last_end: dict[str, int] = {}
    dur = 0.0
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-MAP:"):
            attrs = parse_attrs(line[11:])
            url = urljoin(base, attrs["URI"])
            cur_map = (url, _byterange(attrs["BYTERANGE"], {}, url) if "BYTERANGE" in attrs else None)
        elif line.startswith("#EXT-X-KEY:"):
            if parse_attrs(line[11:]).get("METHOD", "NONE") != "NONE":
                raise Unsupported("encrypted HLS with separate audio is not supported")
        elif line.startswith("#EXT-X-BYTERANGE:"):
            pending_range = line[17:]
        elif line.startswith("#EXTINF:"):
            try:
                dur = float(line[8:].split(",", 1)[0])
            except ValueError:
                dur = 0.0
        elif line.startswith("#"):
            if not segs and line.startswith(_HEADER_TAGS):
                headers.append(line)
        else:
            url = urljoin(base, line)
            br = _byterange(pending_range, last_end, url) if pending_range else None
            pending_range = None
            segs.append(Seg(url, dur, br, cur_map))
            dur = 0.0
    return headers, segs, "#EXT-X-ENDLIST" in text


def rewrite_merged(
    vtext: str, vbase: str, atext: str, abase: str, register: Callable[[Ref], int]
) -> str:
    """One TS playlist from a video playlist and a separate audio playlist.

    Each output segment is one video segment plus the audio segments that overlap
    it, with one more on each side. The relay cuts that audio to the exact time
    range of the video segment, so every output segment has audio and no audio
    packet is sent twice. Audio and video chunk lengths often differ (4.004 s
    video, 4.18 s audio); a "starts inside" rule left some segments with no
    audio, and the TV stopped there.
    """
    vh, vsegs, vended = parse_media(vtext, vbase)
    _, asegs, aended = parse_media(atext, abase)
    if not (vended and aended):
        raise Unsupported("live streams with separate audio are not supported")
    if not vsegs or not asegs:
        raise Unsupported("video or audio playlist has no segments")
    a_start, t = [], 0.0
    for a in asegs:
        a_start.append(t)
        t += a.duration
    out = ["#EXTM3U", *vh, f"#EXT-X-TARGETDURATION:{math.ceil(max(s.duration for s in vsegs))}"]
    t = 0.0
    for i, v in enumerate(vsegs):
        last = i == len(vsegs) - 1
        end = math.inf if last else t + v.duration
        idx = [k for k, a in enumerate(asegs) if a_start[k] < end and a_start[k] + a.duration > t]
        if idx:
            idx = list(range(max(idx[0] - 1, 0), min(idx[-1] + 2, len(asegs))))
        group = [asegs[k] for k in idx]
        vmap = register(Ref("map", v.map[0], v.map[1])) if v.map else None
        amap = None
        if group and group[0].map:
            amap = register(Ref("map", group[0].map[0], group[0].map[1]))
        ref = Ref("mseg", v.url, v.byterange, map_id=vmap,
                  audio=tuple(Ref("aseg", a.url, a.byterange) for a in group), audio_map=amap,
                  duration=0.0 if last else v.duration)
        out.append(f"#EXTINF:{v.duration:.6f},")
        out.append(PATHS["mseg"].format(register(ref)))
        t += v.duration
    out.append("#EXT-X-ENDLIST")
    return "\n".join(out) + "\n"


def audio_rendition(master: str, base: str, group: Optional[str]) -> Optional[str]:
    """URL of the audio playlist for a variant's AUDIO group (DEFAULT=YES first)."""
    if not group:
        return None
    found = []
    for raw in master.splitlines():
        line = raw.strip()
        if line.startswith("#EXT-X-MEDIA:"):
            a = parse_attrs(line[13:])
            if a.get("TYPE") == "AUDIO" and a.get("GROUP-ID") == group and a.get("URI"):
                found.append((a.get("DEFAULT") != "YES", urljoin(base, a["URI"])))
    return min(found)[1] if found else None
