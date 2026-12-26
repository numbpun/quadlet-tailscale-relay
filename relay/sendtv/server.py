"""Relay HTTP server: control API for the extension, media URLs for the TV."""
from __future__ import annotations

import asyncio
import hmac
import logging
import os
import re
import secrets
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urljoin, urlsplit

import aiohttp
from aiohttp import web

from . import hls
from .dlna import DlnaRenderer, Renderer
from .guard import BlockedAddress, GuardResolver, check_url

log = logging.getLogger("sendtv")

FORWARD_HEADERS = ("referer", "origin", "user-agent", "cookie")
PLAYLIST_LIMIT = 5 * 1024 * 1024
# Captured playlists of long videos are large, and the popup sends all of them at once.
MAX_BODY = 40 * 1024 * 1024
SEGMENT_LIMIT = 64 * 1024 * 1024
KEY_LIMIT = 4096
HLS_MIME = "application/vnd.apple.mpegurl"
MAX_REDIRECTS = 5


class UpstreamError(RuntimeError):
    def __init__(self, message: str, status: int = 502) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class Config:
    token: str
    public_base: str  # base URL the TV uses to reach the relay, e.g. http://192.168.1.156:8765
    tv_control_url: str = ""
    allow_private: bool = False  # tests only
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"
    self_base: str = "http://127.0.0.1:8765"  # how the relay reaches itself for checks
    validate: bool = True  # run ffprobe on the relay output before the TV gets it


def clean_headers(raw: dict) -> dict[str, str]:
    out = {}
    for k, v in (raw or {}).items():
        k = str(k).lower()
        if k in FORWARD_HEADERS and isinstance(v, str) and "\n" not in v and "\r" not in v:
            out[k] = v[:8192]
    return out


class Upstream:
    """Fetches from the internet with the guard on every hop."""

    def __init__(self, allow_private: bool = False) -> None:
        self.allow_private = allow_private
        self.http = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(resolver=GuardResolver(allow_private), limit=32),
            timeout=aiohttp.ClientTimeout(total=None, connect=10, sock_read=30),
        )

    async def close(self) -> None:
        await self.http.close()

    async def open(
        self, url: str, headers: dict[str, str], method: str = "GET", extra: Optional[dict] = None
    ) -> aiohttp.ClientResponse:
        """Open url, following redirects by hand so that each hop is checked."""
        hdrs = dict(headers)
        hdrs.update(extra or {})
        first_host = urlsplit(url).hostname
        for _ in range(MAX_REDIRECTS + 1):
            check_url(url, self.allow_private)
            if urlsplit(url).hostname != first_host:
                hdrs.pop("cookie", None)  # never leak cookies to another host
            try:
                resp = await self.http.request(method, url, headers=hdrs, allow_redirects=False)
            except BlockedAddress:
                raise
            except aiohttp.ClientConnectorError as e:
                if isinstance(e.os_error, BlockedAddress):
                    raise e.os_error
                raise UpstreamError(f"cannot reach {urlsplit(url).hostname}: {e.__class__.__name__}")
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                raise UpstreamError(f"cannot reach {urlsplit(url).hostname}: {e.__class__.__name__}")
            if resp.status in (301, 302, 303, 307, 308) and "Location" in resp.headers:
                url = urljoin(url, resp.headers["Location"])
                resp.release()
                continue
            if resp.status >= 400:
                resp.release()
                raise UpstreamError(f"source answered HTTP {resp.status}", 502 if resp.status != 404 else 404)
            resp.final_url = url  # type: ignore[attr-defined]
            return resp
        raise UpstreamError("too many redirects")

    async def read(self, resp: aiohttp.ClientResponse, limit: int) -> bytes:
        chunks, size = [], 0
        try:
            async for chunk in resp.content.iter_chunked(65536):
                size += len(chunk)
                if size > limit:
                    raise UpstreamError("response too large")
                chunks.append(chunk)
        finally:
            resp.release()
        return b"".join(chunks)

    async def get_bytes(
        self, url: str, headers: dict[str, str], limit: int, byterange: Optional[tuple[int, int]] = None
    ) -> tuple[bytes, str]:
        extra = None
        if byterange:
            length, off = byterange
            extra = {"Range": f"bytes={off}-{off + length - 1}"}
        resp = await self.open(url, headers, extra=extra)
        final = resp.final_url  # type: ignore[attr-defined]
        full = byterange is not None and resp.status == 200
        data = await self.read(resp, SEGMENT_LIMIT if full else limit)
        if full:  # server ignored Range
            length, off = byterange
            data = data[off : off + length]
        return data, final


@dataclass
class Session:
    id: str
    headers: dict[str, str]
    kind: str  # "hls" or "mp4"
    source: str  # media playlist URL or MP4 URL
    title: str
    info: dict = field(default_factory=dict)
    refs: list = field(default_factory=list)
    index: dict = field(default_factory=dict)
    maps: dict = field(default_factory=dict)
    text: Optional[str] = None  # playlist captured in the page (already decrypted by the site)
    base: str = ""  # base URL for relative URIs in a captured playlist
    audio_source: str = ""  # separate audio playlist URL (master with an AUDIO group)
    audio_text: Optional[str] = None  # separate audio playlist captured in the page
    audio_base: str = ""
    order: list = field(default_factory=list)  # output segment ids in playlist order
    order_pos: dict = field(default_factory=dict)
    cache: dict = field(default_factory=dict)  # id -> asyncio.Task with the built bytes

    def register(self, ref: hls.Ref) -> int:
        if ref not in self.index:
            n = len(self.refs)
            self.index[ref] = n
            self.refs.append(ref)
            if ref.kind in ("seg", "fseg", "mseg"):
                self.order_pos[n] = len(self.order)
                self.order.append(n)
        return self.index[ref]

    def ref(self, n: int, kind: str) -> hls.Ref:
        if 0 <= n < len(self.refs) and self.refs[n].kind == kind:
            return self.refs[n]
        raise web.HTTPNotFound()


def _looks_mp4(url: str, ctype: str) -> bool:
    return ctype.startswith("video/") or bool(re.search(r"\.(mp4|m4v|mov)(\?|$)", url, re.I))


FFPROBE = "ffprobe"


async def probe_bytes(data: bytes) -> set[str]:
    """Codec types (video, audio) that ffprobe finds in a chunk of media."""
    proc = await asyncio.create_subprocess_exec(
        FFPROBE, "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0", "-i", "pipe:0",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(data), timeout=20)
    except asyncio.TimeoutError:
        proc.kill()
        return set()
    return {t.strip() for t in out.decode(errors="replace").split() if t.strip() in ("video", "audio")}


async def detect_tracks(up: Upstream, text: str, base: str, headers: dict[str, str]) -> Optional[str]:
    """'av', 'v' or 'a' from the first segment; None when unknown (for example encrypted)."""
    try:
        _, segs, _ = hls.parse_media(text, base)
    except hls.Unsupported:
        return None
    if not segs:
        return None
    first = segs[0]
    try:
        data = b""
        if first.map:
            data, _ = await up.get_bytes(first.map[0], headers, SEGMENT_LIMIT, first.map[1])
        seg, _ = await up.get_bytes(first.url, headers, SEGMENT_LIMIT, first.byterange)
        data += seg if first.map else hls.strip_fake_header(seg)
    except (UpstreamError, BlockedAddress):
        return None
    found = await probe_bytes(data)
    return ("a" if "video" not in found else "av" if "audio" in found else "v") if found else None


async def classify(up: Upstream, url: str, headers: dict[str, str]) -> dict:
    """Find what a candidate URL is and give it a score (longest video wins)."""
    res: dict = {"url": url, "kind": None, "score": -1}
    try:
        playlist_hint = bool(re.search(r"\.m3u8?(\?|$)", url, re.I))
        extra = None if playlist_hint else {"Range": "bytes=0-1023"}
        resp = await up.open(url, headers, extra=extra)
        ctype = resp.headers.get("Content-Type", "").lower()
        final = resp.final_url  # type: ignore[attr-defined]
        if playlist_hint or "mpegurl" in ctype:
            text = (await up.read(resp, PLAYLIST_LIMIT)).decode("utf-8", "replace")
        else:
            head = await resp.content.read(1024)
            size = None
            cr = resp.headers.get("Content-Range", "")
            if "/" in cr and cr.rsplit("/", 1)[1].isdigit():
                size = int(cr.rsplit("/", 1)[1])
            elif resp.headers.get("Content-Length", "").isdigit() and resp.status == 200:
                size = int(resp.headers["Content-Length"])
            resp.release()
            if not hls.is_playlist(head.decode("utf-8", "replace")):
                if not _looks_mp4(final, ctype):
                    res["error"] = f"not a video ({ctype or 'unknown type'})"
                    return res
                res.update(kind="mp4", size=size, score=(size or 0) / 250_000)
                return res
            text, final = await up.get_bytes(url, headers, PLAYLIST_LIMIT)
            text = text.decode("utf-8", "replace")
        if not hls.is_playlist(text):
            res["error"] = "not an HLS playlist"
            return res
        res["kind"] = "hls"
        media_url = final
        if hls.is_master(text):
            variants = hls.parse_master(text, final)
            if not variants:
                res["error"] = "master playlist has no variants"
                return res
            v = hls.best_variant(variants)
            res["variant"] = {"url": v.url, "bandwidth": v.bandwidth, "resolution": v.resolution}
            audio_url = hls.audio_rendition(text, final, v.audio_group)
            if audio_url:
                res["audio_url"] = audio_url
            raw, media_url = await up.get_bytes(v.url, headers, PLAYLIST_LIMIT)
            text = raw.decode("utf-8", "replace")
        info = hls.media_info(text)
        res.update(
            media_url=media_url,
            duration=info.duration,
            live=not info.ended,
            fmp4=info.fmp4,
            tracks=await detect_tracks(up, text, media_url, headers),
            score=(10**6 if not info.ended else info.duration) + (1 if "variant" in res else 0),
        )
        return res
    except BlockedAddress as e:
        res["error"] = f"blocked: {e}"
    except UpstreamError as e:
        res["error"] = str(e)
    except Exception as e:  # probe must never crash the API
        log.exception("probe failed for %s", url)
        res["error"] = f"probe failed: {e.__class__.__name__}"
    return res


def data_uri_bytes(uri: str) -> bytes:
    import base64
    from urllib.parse import unquote_to_bytes

    head, _, data = uri.partition(",")
    if head.endswith(";base64"):
        return base64.b64decode(data)[:KEY_LIMIT]
    return unquote_to_bytes(data)[:KEY_LIMIT]


def _first_uri(text: str) -> Optional[str]:
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#EXT-X-MAP:"):
            return hls.parse_attrs(line[11:]).get("URI")
        if line and not line.startswith("#"):
            return line
    return None


async def pick_base(up: Upstream, text: str, bases: list[str], headers: dict[str, str]) -> str:
    """Find the base URL for relative URIs: the one where the first segment exists."""
    first = _first_uri(text)
    if first is None:
        raise UpstreamError("the playlist has no segments", 422)
    if re.match(r"https?://", first, re.I):
        return ""
    for b in bases:
        url = urljoin(b, first)
        try:
            resp = await up.open(url, headers, extra={"Range": "bytes=0-0"})
            resp.release()
            return b
        except (UpstreamError, BlockedAddress):
            continue
    raise UpstreamError("the playlist has relative segment paths and no known base URL works", 422)


async def classify_text(up: Upstream, text: str, bases: list[str], headers: dict[str, str]) -> dict:
    """Classify a playlist that the extension captured as text in the page."""
    res: dict = {"url": None, "kind": None, "score": -1, "captured": True}
    try:
        if not hls.is_playlist(text):
            res["error"] = "captured text is not an HLS playlist"
            return res
        if hls.is_master(text):
            variants = hls.parse_master(text, bases[0] if bases else "")
            usable = [v for v in variants if re.match(r"https?://", v.url, re.I)]
            if not usable:
                res["error"] = "only a master playlist was captured. Press play so the player loads the video playlist"
                return res
            r = await classify(up, hls.best_variant(usable).url, headers)
            if r.get("error"):
                r["error"] = ("only a master playlist was captured, and its video playlist cannot be read "
                              f"({r['error']}). Press play so the player loads the video playlist")
            return r
        info = hls.media_info(text)
        base = await pick_base(up, text, bases, headers)
        res.update(
            kind="hls", base=base, duration=info.duration, live=not info.ended, fmp4=info.fmp4,
            tracks=await detect_tracks(up, text, base, headers),
            score=(10**6 if not info.ended else info.duration),
        )
    except BlockedAddress as e:
        res["error"] = f"blocked: {e}"
    except UpstreamError as e:
        res["error"] = str(e)
    except Exception as e:
        log.exception("captured playlist probe failed")
        res["error"] = f"probe failed: {e.__class__.__name__}"
    return res


async def remux_fmp4(ffmpeg: str, init: bytes, seg: bytes) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        ffmpeg, "-hide_banner", "-loglevel", "error", "-copyts",
        "-i", "pipe:0", "-map", "0:v?", "-map", "0:a?", "-c", "copy",
        "-muxdelay", "0", "-muxpreload", "0", "-f", "mpegts", "pipe:1",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(init + seg), timeout=60)
    except asyncio.TimeoutError:
        proc.kill()
        raise UpstreamError("remux timed out", 500)
    if proc.returncode != 0 or not out:
        raise UpstreamError(f"remux failed: {err.decode(errors='replace')[-200:]}", 500)
    return out


async def _run(args: list[str], what: str, timeout: float = 60) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise UpstreamError(f"{what} timed out", 500)
    if proc.returncode != 0:
        raise UpstreamError(f"{what} failed: {err.decode(errors='replace')[-200:]}", 500)
    return out


async def merge_av(ffmpeg: str, video: bytes, audio: bytes, duration: float = 0.0) -> bytes:
    """Mux one video chunk with its audio into one MPEG-TS chunk (no re-encode).

    The audio is cut to [video start, video start + duration) with the original
    timestamps, so consecutive chunks join with no gap and no repeated audio.
    duration 0 means "keep audio to the end" (last chunk).
    """
    import tempfile

    with tempfile.TemporaryDirectory(prefix="sendtv-") as d:
        vpath, apath, cpath = (os.path.join(d, n) for n in ("v.bin", "a.bin", "a.ts"))
        with open(vpath, "wb") as f:
            f.write(video)
        with open(apath, "wb") as f:
            f.write(audio)
        pts = await _run([FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=pts_time",
                          "-of", "csv=p=0", vpath], "video timing")
        times = [float(x) for x in pts.decode().split() if x.strip().replace(".", "", 1).isdigit()]
        if not times:
            raise UpstreamError("video chunk has no timestamps", 500)
        t0 = min(times)
        cut = ["-ss", f"{t0:.6f}"] + (["-to", f"{t0 + duration:.6f}"] if duration > 0 else [])
        await _run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-copyts", "-i", apath,
                    "-map", "0:a:0", "-c", "copy", *cut, "-output_ts_offset", f"{t0:.6f}",
                    "-muxdelay", "0", "-muxpreload", "0", "-f", "mpegts", cpath], "audio cut")
        out = await _run([ffmpeg, "-hide_banner", "-loglevel", "error", "-copyts", "-i", vpath, "-i", cpath,
                          "-map", "0:v:0", "-map", "1:a:0?", "-c", "copy",
                          "-muxdelay", "0", "-muxpreload", "0", "-f", "mpegts", "pipe:1"], "audio and video merge")
    if not out:
        raise UpstreamError("audio and video merge gave no data", 500)
    return out


def rank(results: list[dict]) -> None:
    """Pair video-only streams with audio-only streams of the same length, then score.

    Order: video with audio > video only > unknown > audio only > errors.
    """
    audio = [r for r in results if not r.get("error") and r.get("kind") == "hls" and r.get("tracks") == "a"]
    for r in results:
        if r.get("error") or r.get("kind") is None:
            r["score"] = -1
            continue
        if r.get("kind") == "hls" and r.get("tracks") == "v" and not r.get("audio_url") and audio:
            dur = r.get("duration") or 0
            best = min(audio, key=lambda a: abs((a.get("duration") or 0) - dur))
            if abs((best.get("duration") or 0) - dur) <= max(2.0, 0.02 * dur):
                r["pair"] = best["index"]
        if r.get("kind") == "hls":
            base = r.get("duration") or 0
        else:
            base = (r.get("size") or 0) / 250_000
        if r.get("live"):
            base = 1e5
        tracks = r.get("tracks")
        if r.get("kind") == "mp4" or tracks == "av" or "pair" in r or r.get("audio_url"):
            bonus = 3e6
        elif tracks == "v":
            bonus = 2e6
        elif tracks is None:
            bonus = 1e6
        else:  # audio only
            bonus = 0
        r["score"] = bonus + base
    results.sort(key=lambda r: r["score"], reverse=True)


class Relay:
    def __init__(self, cfg: Config, renderer: Optional[Renderer] = None) -> None:
        self.cfg = cfg
        self.renderer = renderer
        self.up: Optional[Upstream] = None
        self.session: Optional[Session] = None
        self.pending: Optional[Session] = None  # being checked; the TV still plays self.session
        self._lan_http: Optional[aiohttp.ClientSession] = None

    # ---------- lifecycle
    async def on_startup(self, app: web.Application) -> None:
        self.up = Upstream(self.cfg.allow_private)
        if self.renderer is None:
            self._lan_http = aiohttp.ClientSession()
            self.renderer = DlnaRenderer(self.cfg.tv_control_url, self._lan_http)

    async def on_cleanup(self, app: web.Application) -> None:
        if self.up:
            await self.up.close()
        if self._lan_http:
            await self._lan_http.close()

    # ---------- control API
    @web.middleware
    async def auth(self, request: web.Request, handler):
        if request.path.startswith("/api/"):
            got = request.headers.get("Authorization", "")
            if not hmac.compare_digest(got.encode(), f"Bearer {self.cfg.token}".encode()):
                return web.json_response({"error": "bad token"}, status=401)
        return await handler(request)

    async def _json(self, request: web.Request) -> dict:
        try:
            body = await request.json()
        except web.HTTPRequestEntityTooLarge:
            raise web.HTTPRequestEntityTooLarge(
                max_size=MAX_BODY, actual_size=request.content_length or 0,
                text=f"request too large (limit {MAX_BODY // (1024 * 1024)} MB)")
        except Exception:
            raise web.HTTPBadRequest(text="JSON body needed")
        if not isinstance(body, dict):
            raise web.HTTPBadRequest(text="JSON object needed")
        return body

    def _candidate(self, c: dict) -> Optional[dict]:
        """Normalize one candidate: a stream URL, or a playlist captured as text."""
        if not isinstance(c, dict):
            return None
        out = {"headers": clean_headers(c.get("headers")), "url": c.get("url") if isinstance(c.get("url"), str) else None}
        text = c.get("playlist")
        if isinstance(text, str):
            if len(text) > PLAYLIST_LIMIT:
                return None
            bases = c.get("bases") if isinstance(c.get("bases"), list) else []
            out["playlist"] = text
            out["bases"] = [b for b in bases if isinstance(b, str) and re.match(r"https?://", b)][:10]
        elif out["url"] is None:
            return None
        return out

    async def _classify(self, c: dict) -> dict:
        if "playlist" in c:
            r = await classify_text(self.up, c["playlist"], c["bases"], c["headers"])
            if c["url"] and not r.get("url"):
                r["url"] = c["url"]
            return r
        return await classify(self.up, c["url"], c["headers"])

    async def api_probe(self, request: web.Request) -> web.Response:
        body = await self._json(request)
        cands = body.get("candidates") or []
        if not isinstance(cands, list):
            raise web.HTTPBadRequest(text="candidates must be a list")

        async def one(i, c):
            c = self._candidate(c)
            if c is None:
                return {"index": i, "url": None, "kind": None, "score": -1, "error": "bad candidate"}
            try:
                r = await asyncio.wait_for(self._classify(c), timeout=20)
            except asyncio.TimeoutError:
                r = {"url": c["url"], "kind": None, "score": -1, "error": "probe timed out"}
            r["index"] = i
            return r

        results = list(await asyncio.gather(*(one(i, c) for i, c in enumerate(cands[:30]))))
        rank(results)
        return web.json_response({"results": results})

    async def _rewrite(self, s: Session) -> str:
        text, base = await self._playlist_text(s)
        if s.audio_text is not None or s.audio_source:
            if s.audio_text is not None:
                atext, abase = s.audio_text, s.audio_base
            else:
                raw, abase = await self.up.get_bytes(s.audio_source, s.headers, PLAYLIST_LIMIT)
                atext = raw.decode("utf-8", "replace")
            return hls.rewrite_merged(text, base, atext, abase, s.register)
        return hls.rewrite_media(text, base, s.register)

    async def _playlist_text(self, s: Session) -> tuple[str, str]:
        if s.text is not None:
            return s.text, s.base
        raw, final = await self.up.get_bytes(s.source, s.headers, PLAYLIST_LIMIT)
        return raw.decode("utf-8", "replace"), final

    async def _validate(self, sid: str, need_audio: bool = False) -> Optional[str]:
        """Read the relay output with ffprobe, as the TV will. None means playable."""
        url = f"{self.cfg.self_base}/s/{sid}/index.m3u8"
        proc = await asyncio.create_subprocess_exec(
            self.cfg.ffprobe, "-v", "error", "-rw_timeout", "15000000",
            "-show_entries", "stream=codec_type", "-of", "csv=p=0", url,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=45)
        except asyncio.TimeoutError:
            proc.kill()
            return "checking the video took too long"
        found = out.decode(errors="replace")
        if "video" in found and (not need_audio or "audio" in found):
            return None
        if "video" in found:
            return "the relay merged video and audio, but the result has no audio track"
        detail = err.decode(errors="replace").strip().splitlines()[-1:] or ["no video stream found"]
        return ("the relay cannot read the video segments. The site possibly encrypts the segments "
                f"with its own method ({detail[0][-160:]})")

    async def api_play(self, request: web.Request) -> web.Response:
        body = await self._json(request)
        c = self._candidate(body)
        if c is None:
            raise web.HTTPBadRequest(text="url or playlist needed")
        headers = c["headers"]
        title = str(body.get("title") or "Send to TV")[:200]
        info = await self._classify(c)
        if info.get("error") or info["kind"] is None:
            return web.json_response({"error": info.get("error", "unknown source"), "probe": info}, status=422)
        sid = secrets.token_urlsafe(16)
        if info["kind"] == "hls":
            if info.get("captured"):
                sess = Session(sid, headers, "hls", "", title, info, text=c["playlist"], base=info.get("base", ""))
            else:
                sess = Session(sid, headers, "hls", info["media_url"], title, info)
            if info.get("audio_url"):
                sess.audio_source = info["audio_url"]
            audio = self._candidate(body.get("audio")) if isinstance(body.get("audio"), dict) else None
            if audio is not None and not sess.audio_source:
                if "playlist" in audio:
                    try:
                        sess.audio_text = audio["playlist"]
                        sess.audio_base = await pick_base(self.up, audio["playlist"], audio["bases"], headers)
                    except UpstreamError as e:
                        return web.json_response({"error": f"audio playlist: {e}", "probe": info}, status=422)
                else:
                    sess.audio_source = audio["url"]
            try:  # fail now, not on the TV, for unsupported playlists
                await self._rewrite(sess)
            except hls.Unsupported as e:
                return web.json_response({"error": str(e), "probe": info}, status=422)
            except UpstreamError as e:
                return web.json_response({"error": str(e), "probe": info}, status=502)
            if self.cfg.validate:
                self.pending = sess
                problem = await self._validate(sid, need_audio=bool(sess.audio_text is not None or sess.audio_source))
                self.pending = None
                if problem:
                    return web.json_response({"error": problem, "probe": info}, status=422)
            tv_url, mime = f"{self.cfg.public_base}/s/{sid}/index.m3u8", HLS_MIME
        else:
            sess = Session(sid, headers, "mp4", c["url"], title, info)
            tv_url, mime = f"{self.cfg.public_base}/s/{sid}/video.mp4", "video/mp4"
        self.session = sess
        try:
            await self.renderer.play_url(tv_url, mime, title)
        except Exception as e:
            log.warning("TV play failed: %s", e)
            return web.json_response({"error": f"TV did not accept the video: {e}", "probe": info}, status=502)
        log.info("playing %s%s as session %s", info["kind"], " (captured)" if info.get("captured") else "", sid[:6])
        return web.json_response({"ok": True, "probe": info})

    async def _tv(self, action: str) -> web.Response:
        try:
            await getattr(self.renderer, action)()
        except Exception as e:
            return web.json_response({"error": f"TV {action} failed: {e}"}, status=502)
        if action == "stop":
            self.session = None  # forget headers and cookies
        return web.json_response({"ok": True})

    async def api_pause(self, request): return await self._tv("pause")
    async def api_resume(self, request): return await self._tv("resume")
    async def api_stop(self, request): return await self._tv("stop")

    async def api_status(self, request: web.Request) -> web.Response:
        out: dict = {"session": None}
        if self.session:
            s = self.session
            out["session"] = {"title": s.title, "kind": s.kind, "duration": s.info.get("duration"),
                              "audio": "separate (merged by the relay)" if (s.audio_text is not None or s.audio_source) else "in the video stream"}
        try:
            out["tv"] = await self.renderer.status()
        except Exception as e:
            out["tv"] = {"error": str(e)}
        return web.json_response(out)

    # ---------- media for the TV
    def _session(self, request: web.Request) -> Session:
        sid = request.match_info["sid"]
        for s in (self.session, self.pending):
            if s is not None and hmac.compare_digest(s.id, sid):
                return s
        raise web.HTTPNotFound()

    async def media_playlist(self, request: web.Request) -> web.Response:
        s = self._session(request)
        try:
            text = await self._rewrite(s)
        except UpstreamError as e:
            raise web.HTTPBadGateway(text=str(e))
        return web.Response(text=text, content_type=HLS_MIME)

    # Output segments (seg, fseg, mseg) are built by _build(). The TV reads ahead
    # slowly and some hosts take 10 s for one chunk, so the relay also builds the
    # next PREFETCH segments in the background.
    PREFETCH = 3
    CACHE_MAX = 8

    async def _build(self, s: Session, n: int) -> bytes:
        ref = s.refs[n]
        if ref.kind == "seg":
            data = await self._get(ref, s, SEGMENT_LIMIT)
            return data if ref.encrypted else hls.strip_fake_header(data)
        vinit = await self._init(s, ref.map_id)
        if ref.kind == "fseg":
            return await remux_fmp4(self.cfg.ffmpeg, vinit, await self._get(ref, s, SEGMENT_LIMIT))
        ainit, vseg, *aparts = await asyncio.gather(
            self._init(s, ref.audio_map), self._get(ref, s, SEGMENT_LIMIT),
            *(self._get(a, s, SEGMENT_LIMIT) for a in ref.audio),
        )
        video = vinit + (vseg if ref.map_id is not None else hls.strip_fake_header(vseg))
        if aparts:
            return await merge_av(self.cfg.ffmpeg, video, ainit + b"".join(aparts), ref.duration)
        if ref.map_id is not None:
            return await remux_fmp4(self.cfg.ffmpeg, vinit, vseg)
        return video

    async def _init(self, s: Session, mid: Optional[int]) -> bytes:
        if mid is None:
            return b""
        if mid not in s.maps:
            s.maps[mid] = await self._get(s.refs[mid], s, SEGMENT_LIMIT)
        return s.maps[mid]

    def _start(self, s: Session, n: int) -> asyncio.Task:
        task = s.cache.get(n)
        if task is None or (task.done() and (task.cancelled() or task.exception() is not None)):
            task = asyncio.ensure_future(self._timed_build(s, n))
            task.add_done_callback(lambda t: t.cancelled() or t.exception())  # no "never retrieved" noise
            s.cache[n] = task
        return task

    async def _timed_build(self, s: Session, n: int) -> bytes:
        t = asyncio.get_running_loop().time()
        data = await self._build(s, n)
        took = asyncio.get_running_loop().time() - t
        if took > 5:
            log.info("segment %d took %.1f s to build", s.order_pos.get(n, -1), took)
        return data

    async def media_segment(self, request: web.Request) -> web.Response:
        s = self._session(request)
        kind = request.match_info["kind"]
        n = int(request.match_info["n"])
        s.ref(n, kind)  # 404 for a wrong id or kind
        pos = s.order_pos.get(n, 0)
        task = self._start(s, n)
        for nxt in s.order[pos + 1 : pos + 1 + self.PREFETCH]:
            self._start(s, nxt)
        for old in [k for k in s.cache if s.order_pos.get(k, 0) < pos - 2]:
            s.cache.pop(old)  # keep memory small
        while len(s.cache) > self.CACHE_MAX:
            s.cache.pop(next(iter(s.cache)))
        try:
            data = await asyncio.shield(task)
        except (UpstreamError, web.HTTPException) as e:
            s.cache.pop(n, None)
            msg = e.text if isinstance(e, web.HTTPException) else str(e)
            log.warning("segment %d (%s) failed: %s", pos, kind, msg)
            raise web.HTTPBadGateway(text=msg)
        return web.Response(body=data, content_type="video/mp2t")

    async def media_key(self, request: web.Request) -> web.Response:
        s = self._session(request)
        ref = s.ref(int(request.match_info["n"]), "key")
        if ref.url.startswith("data:"):  # key given inline in the playlist
            body = data_uri_bytes(ref.url)
        else:
            body = await self._get(ref, s, KEY_LIMIT)
        return web.Response(body=body, content_type="application/octet-stream")

    async def _get(self, ref: hls.Ref, s: Session, limit: int) -> bytes:
        for attempt in (1, 2):  # one retry: free hosts drop connections
            try:
                data, _ = await self.up.get_bytes(ref.url, s.headers, limit, ref.byterange)
                return data
            except UpstreamError as e:
                if attempt == 2 or e.status == 404:
                    raise web.HTTPBadGateway(text=str(e))
                await asyncio.sleep(1)
        raise AssertionError("unreachable")

    async def media_mp4(self, request: web.Request) -> web.StreamResponse:
        s = self._session(request)
        if s.kind != "mp4":
            raise web.HTTPNotFound()
        extra = {"Range": request.headers["Range"]} if "Range" in request.headers else None
        try:
            resp = await self.up.open(s.source, s.headers, extra=extra)
        except UpstreamError as e:
            raise web.HTTPBadGateway(text=str(e))
        out = web.StreamResponse(status=resp.status)
        for h in ("Content-Length", "Content-Range", "Accept-Ranges", "Last-Modified", "ETag"):
            if h in resp.headers:
                out.headers[h] = resp.headers[h]
        out.content_type = "video/mp4"
        try:
            await out.prepare(request)
            if request.method != "HEAD":
                async for chunk in resp.content.iter_chunked(256 * 1024):
                    await out.write(chunk)
        except (ConnectionResetError, aiohttp.ClientError, asyncio.CancelledError):
            pass  # the TV closed the connection (seek or stop)
        finally:
            resp.release()
        return out

    async def healthz(self, request: web.Request) -> web.Response:
        return web.Response(text="ok")

    def app(self) -> web.Application:
        app = web.Application(middlewares=[self.auth], client_max_size=MAX_BODY)
        app.on_startup.append(self.on_startup)
        app.on_cleanup.append(self.on_cleanup)
        app.router.add_post("/api/probe", self.api_probe)
        app.router.add_post("/api/play", self.api_play)
        app.router.add_post("/api/pause", self.api_pause)
        app.router.add_post("/api/resume", self.api_resume)
        app.router.add_post("/api/stop", self.api_stop)
        app.router.add_get("/api/status", self.api_status)
        app.router.add_get("/healthz", self.healthz)
        app.router.add_get("/s/{sid}/index.m3u8", self.media_playlist)
        app.router.add_get(r"/s/{sid}/{kind:seg|fseg|mseg}/{n:\d+}.ts", self.media_segment)
        app.router.add_get(r"/s/{sid}/key/{n:\d+}.bin", self.media_key)
        app.router.add_get("/s/{sid}/video.mp4", self.media_mp4)
        return app


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")
    token_file = os.environ.get("RELAY_TOKEN_FILE", "/run/secrets/sendtv-token")
    with open(token_file) as f:
        token = f.read().strip()
    if len(token) < 24:
        raise SystemExit("token must be at least 24 characters")
    port = int(os.environ.get("RELAY_PORT", "8765"))
    cfg = Config(
        token=token,
        public_base=os.environ["RELAY_PUBLIC_BASE"].rstrip("/"),
        tv_control_url=os.environ["TV_CONTROL_URL"],
        self_base=f"http://127.0.0.1:{port}",
    )
    web.run_app(Relay(cfg).app(), host="0.0.0.0", port=port, access_log=None)


if __name__ == "__main__":
    main()
