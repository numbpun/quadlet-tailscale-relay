"""Relay end to end: fake source site + fake TV, real aiohttp and ffmpeg."""
import subprocess

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from conftest import run
from sendtv.server import Config, Relay

TOKEN = "t" * 32
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class FakeTV:
    def __init__(self):
        self.calls = []

    async def play_url(self, url, mime, title): self.calls.append(("play", url, mime, title))
    async def pause(self): self.calls.append(("pause",))
    async def resume(self): self.calls.append(("resume",))
    async def stop(self): self.calls.append(("stop",))
    async def status(self): return {"state": "PLAYING", "position": 1.0, "duration": 12.0}


def source_app(media, seen):
    """A fake streaming host. Every media route needs the right Referer."""
    @web.middleware
    async def need_referer(request, handler):
        seen.append((request.path, dict(request.headers)))
        if request.path.startswith("/open/"):
            return await handler(request)
        if request.headers.get("Referer") != "https://player.example/embed/1":
            return web.Response(status=403, text="hotlink")
        return await handler(request)

    app = web.Application(middlewares=[need_referer])
    base = ""

    async def master(request):
        return web.Response(text="#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=900000,RESOLUTION=320x240\n/ts/media.m3u8\n"
                                 "#EXT-X-STREAM-INF:BANDWIDTH=100000\n/ts/media.m3u8?low\n",
                            content_type="application/vnd.apple.mpegurl")

    async def ad(request):
        return web.Response(text="#EXTM3U\n#EXTINF:5,\n/ts/s0.ts\n#EXT-X-ENDLIST\n",
                            content_type="application/vnd.apple.mpegurl")

    async def redirect_home(request):
        raise web.HTTPFound("http://127.0.0.1:1/secret")

    async def fake_png(request):
        data = (media / "ts" / "s0.ts").read_bytes()
        return web.Response(body=b"\x89PNG\r\n\x1a\n" + b"\0" * 64 + data, content_type="image/png")

    async def fake_png_playlist(request):
        return web.Response(text="#EXTM3U\n#EXTINF:4,\n/png/0.png\n#EXT-X-ENDLIST\n")

    app.router.add_get("/master.m3u8", master)
    app.router.add_get("/ad.m3u8", ad)
    app.router.add_get("/open/redirect.m3u8", redirect_home)
    app.router.add_get("/png/0.png", fake_png)
    app.router.add_get("/png/list.m3u8", fake_png_playlist)
    app.router.add_static("/ts", media / "ts")
    app.router.add_static("/fm", media / "fm")
    app.router.add_static("/file", media)
    return app


async def setup(media, allow_private=True):
    seen = []
    src = TestServer(source_app(media, seen))
    await src.start_server()
    tv = FakeTV()
    relay = Relay(Config(token=TOKEN, public_base="http://relay.test", allow_private=allow_private), renderer=tv)
    client = TestClient(TestServer(relay.app()))
    await client.start_server()
    origin = f"http://127.0.0.1:{src.port}"
    return src, client, tv, origin, seen


HDRS = {"Referer": "https://player.example/embed/1", "User-Agent": "Brave test", "X-Evil": "drop me"}


def tv_path(tv):
    return tv.calls[-1][1].replace("http://relay.test", "")


@run
async def test_api_needs_token(media):
    src, client, tv, origin, _ = await setup(media)
    try:
        r = await client.post("/api/play", json={"url": origin + "/master.m3u8"})
        assert r.status == 401
        r = await client.post("/api/play", json={"url": origin + "/master.m3u8"}, headers={"Authorization": "Bearer nope"})
        assert r.status == 401
    finally:
        await client.close(); await src.close()


@run
async def test_probe_ranks_main_video_over_ad(media):
    src, client, tv, origin, _ = await setup(media)
    try:
        r = await client.post("/api/probe", headers=AUTH, json={"candidates": [
            {"url": origin + "/ad.m3u8", "headers": HDRS},
            {"url": origin + "/master.m3u8", "headers": HDRS},
            {"url": origin + "/file/src.mp4", "headers": HDRS},
        ]})
        res = (await r.json())["results"]
        assert res[0]["url"].endswith("/master.m3u8")
        assert res[0]["variant"]["bandwidth"] == 900000 and res[0]["duration"] >= 11
        kinds = {x["url"].rsplit("/", 1)[1]: x["kind"] for x in res}
        assert kinds == {"master.m3u8": "hls", "ad.m3u8": "hls", "src.mp4": "mp4"}
    finally:
        await client.close(); await src.close()


@run
async def test_play_ts_hls_forwards_only_allowed_headers(media):
    src, client, tv, origin, seen = await setup(media)
    try:
        r = await client.post("/api/play", headers=AUTH, json={"url": origin + "/master.m3u8", "headers": HDRS, "title": "Film"})
        assert r.status == 200, await r.text()
        assert tv.calls[-1][2] == "application/vnd.apple.mpegurl" and tv.calls[-1][3] == "Film"
        pl = await (await client.get(tv_path(tv))).text()
        assert "127.0.0.1" not in pl
        segs = [l for l in pl.splitlines() if l and not l.startswith("#")]
        assert segs[0].startswith("seg/")
        base = tv_path(tv).rsplit("/", 1)[0]
        body = await (await client.get(f"{base}/{segs[0]}")).read()
        assert body[0] == 0x47
        assert all("X-Evil" not in h for _, h in seen)
        assert any(h.get("User-Agent") == "Brave test" for _, h in seen)
    finally:
        await client.close(); await src.close()


@run
async def test_without_referer_source_refuses(media):
    src, client, tv, origin, _ = await setup(media)
    try:
        r = await client.post("/api/play", headers=AUTH, json={"url": origin + "/master.m3u8"})
        assert r.status == 422
        assert "403" in (await r.json())["error"]
    finally:
        await client.close(); await src.close()


@run
async def test_fmp4_is_remuxed_to_ts(media, tmp_path):
    src, client, tv, origin, _ = await setup(media)
    try:
        r = await client.post("/api/play", headers=AUTH, json={"url": origin + "/fm/media.m3u8", "headers": HDRS})
        assert r.status == 200, await r.text()
        pl = await (await client.get(tv_path(tv))).text()
        assert "EXT-X-MAP" not in pl
        segs = [l for l in pl.splitlines() if l and not l.startswith("#")]
        base = tv_path(tv).rsplit("/", 1)[0]
        out = b""
        for s in segs:
            assert s.startswith("fseg/")
            body = await (await client.get(f"{base}/{s}")).read()
            assert body[0] == 0x47 and body[188] == 0x47
            out += body
        f = tmp_path / "joined.ts"
        f.write_bytes(out)
        dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(f)],
                                   capture_output=True, text=True, check=True).stdout)
        assert 11 <= dur <= 13
    finally:
        await client.close(); await src.close()


@run
async def test_fake_png_segment_is_cleaned(media):
    src, client, tv, origin, _ = await setup(media)
    try:
        r = await client.post("/api/play", headers=AUTH, json={"url": origin + "/png/list.m3u8", "headers": HDRS})
        assert r.status == 200, await r.text()
        base = tv_path(tv).rsplit("/", 1)[0]
        body = await (await client.get(f"{base}/seg/0.ts")).read()
        assert body[:1] == b"\x47"
    finally:
        await client.close(); await src.close()


@run
async def test_mp4_range_passthrough(media):
    src, client, tv, origin, _ = await setup(media)
    try:
        r = await client.post("/api/play", headers=AUTH, json={"url": origin + "/file/src.mp4", "headers": HDRS})
        assert r.status == 200, await r.text()
        assert tv.calls[-1][2] == "video/mp4"
        r = await client.get(tv_path(tv), headers={"Range": "bytes=100-199"})
        assert r.status == 206 and len(await r.read()) == 100
        assert r.headers["Content-Range"].startswith("bytes 100-199/")
        h = await client.head(tv_path(tv))
        assert h.status == 200 and int(h.headers["Content-Length"]) == (media / "src.mp4").stat().st_size
    finally:
        await client.close(); await src.close()


@run
async def test_stop_forgets_session(media):
    src, client, tv, origin, _ = await setup(media)
    try:
        await client.post("/api/play", headers=AUTH, json={"url": origin + "/master.m3u8", "headers": HDRS})
        path = tv_path(tv)
        assert (await client.get(path)).status == 200
        assert (await client.get(path.replace("/s/", "/s/x"))).status == 404
        await client.post("/api/pause", headers=AUTH)
        await client.post("/api/stop", headers=AUTH)
        assert [c[0] for c in tv.calls] == ["play", "pause", "stop"]
        assert (await client.get(path)).status == 404
    finally:
        await client.close(); await src.close()


@run
async def test_guard_blocks_local_source_and_redirects(media):
    src, client, tv, origin, _ = await setup(media, allow_private=False)
    try:
        r = await client.post("/api/play", headers=AUTH, json={"url": origin + "/master.m3u8", "headers": HDRS})
        assert r.status == 422 and "blocked" in (await r.json())["error"]
        r = await client.post("/api/play", headers=AUTH, json={"url": "http://localhost:8123/api/states"})
        assert r.status == 422 and "blocked" in (await r.json())["error"]
        assert tv.calls == []
    finally:
        await client.close(); await src.close()


@run
async def test_redirect_to_home_address_is_blocked(media, monkeypatch):
    import sendtv.server as srv
    from sendtv.guard import check_url as real_check

    src, client, tv, origin, _ = await setup(media, allow_private=False)
    # Treat only the fake source as "public"; every other hop gets the real check.
    monkeypatch.setattr(srv, "check_url", lambda url, allow=False: None if url.startswith(origin) else real_check(url))
    try:
        r = await client.post("/api/play", headers=AUTH, json={"url": origin + "/open/redirect.m3u8"})
        body = await r.json()
        assert r.status == 422 and "blocked" in body["error"] and "127.0.0.1" in body["error"]
    finally:
        await client.close(); await src.close()
