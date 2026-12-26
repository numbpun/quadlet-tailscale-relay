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
    relay.cfg.self_base = f"http://127.0.0.1:{client.port}"  # for the ffprobe check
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


# ---------- playlists captured in the page (sites that encrypt their playlist URLs)

def chunk_routes(app, media):
    """Disguised chunks like the real site: .html names, junk in front, Referer needed."""
    async def chunk(request):
        n = int(request.match_info["n"])
        data = (media / "ts" / f"s{n}.ts").read_bytes()
        return web.Response(body=b"<html><body>not a video</body></html>\n" + data, content_type="text/html")

    async def scrambled(request):
        n = int(request.match_info["n"])
        data = bytearray((media / "ts" / f"s{n}.ts").read_bytes())
        for i in range(len(data)):
            data[i] ^= 0x5A  # the site's own "encryption"
        return web.Response(body=bytes(data), content_type="text/html")

    app.router.add_get(r"/chunks/{n:\d+}.html", chunk)
    app.router.add_get(r"/scrambled/{n:\d+}.html", scrambled)


def ts_playlist(media, prefix):
    """The decrypted playlist text, as the player sees it, with chunk URLs."""
    out, n = [], 0
    for line in (media / "ts" / "media.m3u8").read_text().splitlines():
        if line.endswith(".ts"):
            out.append(f"{prefix}/{n}.html")
            n += 1
        else:
            out.append(line)
    return "\n".join(out) + "\n"


async def setup_capture(media, **kw):
    seen = []
    app = source_app(media, seen)
    chunk_routes(app, media)
    src = TestServer(app)
    await src.start_server()
    tv = FakeTV()
    relay = Relay(Config(token=TOKEN, public_base="http://relay.test", allow_private=True), renderer=tv)
    client = TestClient(TestServer(relay.app()))
    await client.start_server()
    relay.cfg.self_base = f"http://127.0.0.1:{client.port}"
    client.relay = relay
    return src, client, tv, f"http://127.0.0.1:{src.port}", seen


@run
async def test_captured_playlist_with_disguised_chunks_plays(media):
    src, client, tv, origin, _ = await setup_capture(media)
    try:
        text = ts_playlist(media, origin + "/chunks")
        r = await client.post("/api/play", headers=AUTH, json={"playlist": text, "headers": HDRS, "title": "Captured"})
        assert r.status == 200, await r.text()
        assert tv.calls[-1][0] == "play"
        pl = await (await client.get(tv_path(tv))).text()
        assert "chunks" not in pl and "seg/0.ts" in pl
        body = await (await client.get(tv_path(tv).rsplit("/", 1)[0] + "/seg/0.ts")).read()
        assert body[0] == 0x47 and body[188] == 0x47
    finally:
        await client.close(); await src.close()


@run
async def test_captured_relative_playlist_uses_working_base(media):
    src, client, tv, origin, _ = await setup_capture(media)
    try:
        text = (media / "ts" / "media.m3u8").read_text()  # relative s0.ts, s1.ts...
        bases = ["https://nothing.invalid/x/list.m3u8", origin + "/ts/media.m3u8"]
        r = await client.post("/api/probe", headers=AUTH, json={"candidates": [
            {"url": "captured", "playlist": text, "bases": bases, "headers": HDRS}]})
        res = (await r.json())["results"][0]
        assert res["kind"] == "hls" and res["base"] == bases[1] and res["index"] == 0
        r = await client.post("/api/play", headers=AUTH, json={"playlist": text, "bases": bases, "headers": HDRS})
        assert r.status == 200, await r.text()
    finally:
        await client.close(); await src.close()


@run
async def test_captured_master_only_gives_clear_error(media):
    src, client, tv, origin, _ = await setup_capture(media)
    try:
        text = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=900000\nhttps://worker.invalid/enc?d=abc\n"
        r = await client.post("/api/play", headers=AUTH, json={"playlist": text, "headers": HDRS})
        assert r.status == 422 and "master playlist" in (await r.json())["error"]
    finally:
        await client.close(); await src.close()


@run
async def test_custom_encrypted_segments_fail_before_the_tv(media):
    src, client, tv, origin, _ = await setup_capture(media)
    try:
        text = ts_playlist(media, origin + "/scrambled")
        r = await client.post("/api/play", headers=AUTH, json={"playlist": text, "headers": HDRS})
        assert r.status == 422
        assert "cannot read the video segments" in (await r.json())["error"]
        assert tv.calls == []
    finally:
        await client.close(); await src.close()


@run
async def test_inline_data_key_is_served(media):
    import base64
    src, client, tv, origin, _ = await setup_capture(media)
    try:
        key = base64.b64encode((media / "enc" / "k.key").read_bytes()).decode()
        text = (media / "enc" / "media.m3u8").read_text().replace("KEYURI", f"data:text/plain;base64,{key}")
        r = await client.post("/api/play", headers=AUTH, json={
            "playlist": text, "bases": [origin + "/file/enc/media.m3u8"], "headers": HDRS})
        assert r.status == 200, await r.text()  # ffprobe decrypted it through the relay
        pl = await (await client.get(tv_path(tv))).text()
        assert 'URI="key/0.bin"' in pl
        k = await (await client.get(tv_path(tv).rsplit("/", 1)[0] + "/key/0.bin")).read()
        assert k == (media / "enc" / "k.key").read_bytes()
    finally:
        await client.close(); await src.close()


@run
async def test_probe_accepts_large_captured_playlists(media):
    """Three captured playlists of a long video are more than 1 MB together."""
    src, client, tv, origin, _ = await setup(media)
    try:
        seg = "#EXTINF:4,\nhttps://cdn.example/" + "a" * 400 + ".html\n"
        pl = "#EXTM3U\n#EXT-X-TARGETDURATION:4\n" + seg * 900 + "#EXT-X-ENDLIST\n"
        cands = [{"url": f"captured {i}", "playlist": pl} for i in range(3)]
        r = await client.post("/api/probe", headers=AUTH, json={"candidates": cands})
        assert r.status == 200, await r.text()
        assert len((await r.json())["results"]) == 3
    finally:
        await client.close(); await src.close()


# ---------- separate video and audio playlists (sound was missing on the TV)

def captured(media, name, origin):
    """Playlist text as the page hook captures it: absolute, disguised chunk URLs."""
    text = (media / name / "media.m3u8").read_text()
    text = text.replace('URI="init.mp4"', f'URI="{origin}/file/{name}/init.mp4"')
    return "\n".join(f"{origin}/file/{name}/{l}" if l.endswith(".m4s") else l for l in text.splitlines()) + "\n"


async def tracks_of(client, path):
    import subprocess as sp
    body = await (await client.get(path)).read()
    out = sp.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "csv=p=0", "-i", "pipe:0"],
                 input=body, capture_output=True, check=True).stdout.decode()
    return sorted(set(out.split()))


@run
async def test_probe_pairs_video_with_audio_and_ranks_it_first(media):
    src, client, tv, origin, _ = await setup_capture(media)
    try:
        master = ('#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",URI="https://w.invalid/enc?x=1"\n'
                  '#EXT-X-STREAM-INF:BANDWIDTH=1,AUDIO="a"\nhttps://w.invalid/enc?x=2\n')
        cands = [
            {"url": "c1", "playlist": master, "headers": HDRS},
            {"url": "c2", "playlist": captured(media, "sa", origin), "headers": HDRS},
            {"url": "c3", "playlist": captured(media, "sv", origin), "headers": HDRS},
        ]
        res = (await (await client.post("/api/probe", headers=AUTH, json={"candidates": cands})).json())["results"]
        by = {r["index"]: r for r in res}
        assert by[1]["tracks"] == "a" and by[2]["tracks"] == "v"
        assert by[2]["pair"] == 1
        assert res[0]["index"] == 2  # video (with its audio pair) first, not the audio or the master
        assert res[-1]["index"] == 0 and "master" in res[-1]["error"]
    finally:
        await client.close(); await src.close()


@run
async def test_play_merges_captured_video_and_audio(media):
    src, client, tv, origin, _ = await setup_capture(media)
    try:
        r = await client.post("/api/play", headers=AUTH, json={
            "playlist": captured(media, "sv", origin), "headers": HDRS,
            "audio": {"playlist": captured(media, "sa", origin), "headers": HDRS}})
        assert r.status == 200, await r.text()  # ffprobe check needs video AND audio
        pl = await (await client.get(tv_path(tv))).text()
        segs = [l for l in pl.splitlines() if l.startswith("mseg/")]
        assert len(segs) == 3
        base = tv_path(tv).rsplit("/", 1)[0]
        for sgm in segs:
            assert await tracks_of(client, f"{base}/{sgm}") == ["audio", "video"]
        st = await (await client.get("/api/status", headers=AUTH)).json()
        assert st["session"]["audio"].startswith("separate")
    finally:
        await client.close(); await src.close()


@run
async def test_url_master_with_audio_group_is_merged(media):
    src, client, tv, origin, _ = await setup_capture(media)
    try:
        master = ('#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",DEFAULT=YES,URI="/file/sa/media.m3u8"\n'
                  '#EXT-X-STREAM-INF:BANDWIDTH=500000,AUDIO="aud"\n/file/sv/media.m3u8\n')
        (media / "sep_master.m3u8").write_text(master)
        r = await client.post("/api/play", headers=AUTH, json={"url": origin + "/file/sep_master.m3u8", "headers": HDRS})
        assert r.status == 200, await r.text()
        assert (await r.json())["probe"]["audio_url"].endswith("/file/sa/media.m3u8")
        base = tv_path(tv).rsplit("/", 1)[0]
        assert await tracks_of(client, f"{base}/mseg/2.ts") == ["audio", "video"]
    finally:
        await client.close(); await src.close()


@run
async def test_merged_chunks_join_into_one_clean_synced_stream(media, tmp_path):
    import json
    import subprocess as sp
    src, client, tv, origin, _ = await setup_capture(media)
    try:
        r = await client.post("/api/play", headers=AUTH, json={
            "playlist": captured(media, "sv", origin), "headers": HDRS,
            "audio": {"playlist": captured(media, "sa", origin), "headers": HDRS}})
        assert r.status == 200, await r.text()
        pl = await (await client.get(tv_path(tv))).text()
        base = tv_path(tv).rsplit("/", 1)[0]
        joined = b""
        for sgm in [l for l in pl.splitlines() if l.startswith("mseg/")]:
            joined += await (await client.get(f"{base}/{sgm}")).read()
        f = tmp_path / "all.ts"
        f.write_bytes(joined)
        dec = sp.run(["ffmpeg", "-v", "error", "-i", str(f), "-f", "null", "-"], capture_output=True, text=True)
        assert dec.returncode == 0 and dec.stderr.strip() == "", dec.stderr
        info = json.loads(sp.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,start_time,duration",
                                  "-of", "json", str(f)], capture_output=True, text=True, check=True).stdout)
        st = {s["codec_type"]: s for s in info["streams"]}
        assert abs(float(st["video"]["start_time"]) - float(st["audio"]["start_time"])) < 0.1
        assert abs(float(st["video"]["duration"]) - float(st["audio"]["duration"])) < 0.3
        assert 11 <= float(st["video"]["duration"]) <= 13
    finally:
        await client.close(); await src.close()


@run
async def test_misaligned_audio_every_chunk_has_audio_and_no_repeats(media, tmp_path):
    """The real site: audio and video chunks differ in length. The TV stopped at a chunk with no audio."""
    import subprocess as sp
    src, client, tv, origin, _ = await setup_capture(media)
    try:
        r = await client.post("/api/play", headers=AUTH, json={
            "playlist": captured(media, "sv", origin), "headers": HDRS,
            "audio": {"playlist": captured(media, "sa6", origin), "headers": HDRS}})
        assert r.status == 200, await r.text()
        pl = await (await client.get(tv_path(tv))).text()
        base = tv_path(tv).rsplit("/", 1)[0]
        joined = b""
        for sgm in [l for l in pl.splitlines() if l.startswith("mseg/")]:
            assert await tracks_of(client, f"{base}/{sgm}") == ["audio", "video"], sgm
            joined += await (await client.get(f"{base}/{sgm}")).read()
        f = tmp_path / "all.ts"
        f.write_bytes(joined)
        pts = [float(x.strip(",")) for x in sp.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
                                         "packet=pts_time", "-of", "csv=p=0", str(f)],
                                        capture_output=True, text=True, check=True).stdout.split()]
        assert all(b > a for a, b in zip(pts, pts[1:])), "audio packet repeated or out of order"
        gaps = [b - a for a, b in zip(pts, pts[1:])]
        assert max(gaps) < 0.05, f"audio gap {max(gaps):.3f} s"
        assert 11.5 <= pts[-1] - pts[0] <= 12.5
    finally:
        await client.close(); await src.close()


@run
async def test_next_segments_are_prefetched(media):
    src, client, tv, origin, seen = await setup_capture(media)
    try:
        r = await client.post("/api/play", headers=AUTH, json={"playlist": captured(media, "sv", origin), "headers": HDRS})
        assert r.status == 200, await r.text()
        pl = await (await client.get(tv_path(tv))).text()
        base = tv_path(tv).rsplit("/", 1)[0]
        first = [l for l in pl.splitlines() if l.startswith("fseg/")][0]
        sess = client.relay.session
        sess.cache.clear()
        assert (await client.get(f"{base}/{first}")).status == 200
        # the TV asked only for the first; the next ones are already being built
        assert [sess.order_pos[k] for k in sess.cache] == [0, 1, 2]
    finally:
        await client.close(); await src.close()
