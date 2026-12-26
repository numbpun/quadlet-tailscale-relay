# Send to TV

Play a video from an ad-filled streaming page on the Samsung TV, with no ads.
The page runs only in Brave on the laptop. A relay on the Halo gives the stream
to the TV's built-in DLNA player. See `docs/design.md`.

## Parts

- `extension/`: Brave extension (Manifest V3). It records stream requests and sends the best one.
- `relay/`: Python aiohttp relay in a rootless podman container.
- `deploy/`: Quadlet unit and installer for the Halo.

## Install the relay (on the Halo)

```bash
deploy/install.sh <halo-lan-ip> <tv-ip>   # host port 8780 by default
```

The installer makes a random token in `~/.config/samsung-fix/token` (mode 600) one time,
and gives it to the container as the podman secret `sendtv-token`.

## Install the extension (on the Mac)

1. Get the repo on the Mac (`git clone` of `numbpun/samsung-fix`).
2. Open `brave://extensions`, set **Developer mode** on, click **Load unpacked**, and select `extension/`.
3. Open the extension **Options**. Set the relay address to `http://<halo-tailscale-ip>:8780`.
   Paste the token from `~/.config/samsung-fix/token` on the Halo. Click **Save and test**.

## Use

1. Open the video page in Brave and press play one time.
2. Click the extension icon, then **Send to TV**.
3. Use Pause, Play and Stop in the popup. You can close the tab.

## Tests

```bash
podman build --target test -t sendtv-relay-test relay && podman run --rm sendtv-relay-test
```
