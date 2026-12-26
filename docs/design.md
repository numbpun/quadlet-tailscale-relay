# Send to TV: design

Status: agreed with the owner on 2026-12-26 (grilling session). POC built; relay live on the Halo
(host port 8780, IPv4 only). Extension not yet tested in Brave on the Mac.

## Goal

You find a video on a free streaming site with many ads. You click one button in
Brave on the laptop. The video plays on the Samsung TV with no ads. The laptop is
then free for work. No screen share, no HDMI, no AirPlay.

## Scope

- In scope: free streaming sites with embedded players (HLS `.m3u8`, sometimes MP4).
- Out of scope: DRM services (Netflix, Disney+, Prime). The TV apps do that.
- No new hardware.

## Flow

1. You open the page in **Brave on the Mac**, with Proton VPN and Shields on (as now),
   and press play one time. The ad page runs only on the laptop. No page code runs on
   the Halo or on the TV.
2. A private **Brave extension** (Manifest V3, plain JavaScript, no build step) records
   the stream requests (`.m3u8`, `.mp4`) of the tab and the headers they use
   (`Referer`, `Origin`, `User-Agent`, `Cookie`). The icon shows a badge.
3. You click **Send to TV**. The relay probes the candidates and ranks them (longest
   video first, master playlist preferred). The best one is sent. A "more" list
   lets you pick a different stream.
4. The extension pauses and mutes the video in the laptop tab. You can close the tab.
5. The **relay** on the Halo tells the TV's **built-in DLNA player** to play a URL on
   the relay. The relay fetches the stream with the recorded headers and gives it to
   the TV. It does not re-encode. It converts fMP4 HLS segments to MPEG-TS.
6. You control playback from the extension popup (play, pause, stop).

The TV video traffic does not use a VPN. The goal is no ads and seamless playback.

## Facts from TV tests (2026-12-26, UN55TU8300, DLNA at `http://192.168.1.153:9197/dmr`)

| Stream | Result |
|---|---|
| MP4 | plays |
| MPEG-TS file | plays |
| HLS with TS segments | plays |
| HLS master playlist | plays |
| HLS with AES-128 segment encryption | plays (TV fetches the key) |
| HLS with fMP4 segments | stalls; player hangs until another stream is sent |
| DLNA pause / play | works |
| DLNA seek on HLS | refused |

The TV sends no `Referer` and uses `User-Agent: samsung-agent/1.1`. Thus a relay is
necessary for players that check headers.

## Components

### Brave extension (`extension/`)

- `webRequest` observer (non-blocking, `extraHeaders`) records stream candidates per tab
  in `chrome.storage.session`.
- Popup: Send to TV, candidate list, play / pause / stop, status.
- Options: relay URL (Tailscale address of the Halo) and token.
- Loaded with "Load unpacked" in `brave://extensions`.

### Relay (`relay/`)

- Python 3.13, aiohttp. ffmpeg only for fMP4 to TS remux. Container image from
  `relay/Containerfile` (base `python:3.13-slim`). Rootless podman on the Halo.
- Control API (needs `Authorization: Bearer <token>`): `POST /api/probe`, `POST /api/play`,
  `POST /api/pause`, `POST /api/resume`, `POST /api/stop`, `GET /api/status`.
- Media URLs for the TV: `/s/<session-id>/...`. The session id is a 128-bit random value.
  The TV cannot send a token, so the unguessable id protects these URLs. One session
  at a time. A new play request deletes the old session.
- The relay talks DLNA (SOAP AVTransport) to the TV directly. It does not use
  Home Assistant.

## Sites that encrypt their playlists (added 2026-12-26)

Some sites give the player an encrypted source (`{"enc":"..."}`), download the playlist as
binary data, and decrypt it with their own page code. Segment files have disguised names
(`.html`) on unrelated domains. A URL captured from network traffic is then useless.

The fix uses one fact: every HLS player must parse the plain playlist text at the end.

- `extension/hook.js` runs in the page (MAIN world, all frames, `document_start`). It wraps
  `String.prototype` `indexOf`, `split`, `match`, `matchAll`, `replace` and `RegExp.prototype`
  `exec`, `test`. When one of them gets a string that starts with `#EXTM3U`, it sends a copy
  to the extension. It does not change any result.
- The background worker stores the captured text. At send time it finds the headers that the
  player used for the first segment, from a per-tab request log in memory.
- The relay accepts `{playlist, bases, headers}`. It finds the base URL for relative paths by
  testing the first segment. It removes junk in front of the TS data, as before.
- Before the TV gets the stream, the relay runs `ffprobe` on its own output. If the segments
  use the site's own encryption, the popup shows a clear error and the TV is not changed.

Separate video and audio (found on the same site, 2026-12-26): the site uses fMP4 with
separate video and audio playlists. The TV DLNA player plays one stream, so the TV had no
sound. Now the relay finds the tracks of each playlist (ffprobe on the first segment),
pairs a video-only playlist with the audio-only playlist of the same length, and ranks
video + audio first. For each video segment it fetches the audio segments that start in that
time range and muxes them with ffmpeg (`-copyts`, no re-encode) into one TS segment.
A master playlist URL with an `#EXT-X-MEDIA TYPE=AUDIO` group uses the same merge.
Verified on the TV with Apple's bipbop advanced fMP4 stream. Start-up takes about 20 s
at 1080p, because the relay merges each chunk when the TV asks for it.

Not solved yet: segments with custom encryption. The planned fallback is to capture the
decrypted media from `SourceBuffer.appendBuffer` in the tab. That needs the tab to stay open.

## Safety rules

1. The control API accepts commands only with the secret token.
2. The relay refuses private, loopback, link-local, CGNAT/Tailscale (`100.64.0.0/10`),
   multicast and reserved addresses as video sources. It checks each redirect and
   each DNS answer (a resolver filter stops DNS rebinding).
3. The relay forwards only `Referer`, `Origin`, `User-Agent` and `Cookie`. It keeps them
   in memory only and deletes them when the session stops.
4. The relay runs in a rootless container with no host files, no secrets except its
   token, and no Home Assistant access. Ports bind IPv4 only (LAN + Tailscale).

## Sprints

- **POC (sprint 1):** extension detect and send; relay with headers, HLS and MP4,
  fMP4 to TS; play, pause, stop; safety rules.
- **Sprint 2:** seek through the relay (playlist that starts at a time; ±30 s and
  go to time), phone remote page, TV wake through Home Assistant (reuse the
  home-ecosystem wake path, outside the relay container), clear errors.
- **Sprint 3:** subtitles (probably burned in with the Halo GPU), removal of ad clips
  inside the HLS stream (`#EXT-X-DISCONTINUITY` blocks), Proton WireGuard tunnel for the
  relay if streams fail with 403 because they are tied to the laptop VPN IP.

## POC live results (2026-12-26)

- Public HLS (TS, master with 1080p variant) played on the TV through the relay.
- Pause, play and stop through the relay API worked. A request with no token got 401.
- Local fMP4 HLS, remuxed to TS by the relay, played on the TV (it stalls when sent direct).
- Port 8765 is used by `jarvis-google-adapter`, so the relay uses host port 8780.
- pasta binds IPv6 too unless the container uses `Network=pasta:-4`.

## Open facts to check

- TV remote pause and seek during DLNA playback.
- Tailscale on the Mac while Proton VPN is on.
- The extension on real sites: Brave Shields, players in iframes, and the stream ranking.
- A fixed LAN address for the Halo and the TV (DHCP reservation). The relay config uses both.
- Sprint 3: Proton free plan manual WireGuard configs.
