#!/usr/bin/env bash
# Build and start the relay as a rootless podman user service on the Halo.
# Usage: deploy/install.sh <halo-lan-ip> <tv-ip> [host-port]
set -euo pipefail
LAN_IP=${1:?halo LAN IP}
TV_IP=${2:?TV IP}
HOST_PORT=${3:-8780}  # 8765 is used by jarvis-google-adapter
cd "$(dirname "$0")/.."
podman build -q --target runtime -t sendtv-relay:latest relay
TOKEN_FILE="$HOME/.config/samsung-fix/token"
if [ ! -s "$TOKEN_FILE" ]; then
  mkdir -p "$(dirname "$TOKEN_FILE")"
  (umask 077; openssl rand -hex 24 > "$TOKEN_FILE")
fi
podman secret rm sendtv-token >/dev/null 2>&1 || true
podman secret create sendtv-token "$TOKEN_FILE" >/dev/null
mkdir -p "$HOME/.config/containers/systemd"
sed -e "s#@HOST_PORT@#$HOST_PORT#" \
    -e "s#@PUBLIC_BASE@#http://$LAN_IP:$HOST_PORT#" \
    -e "s#@TV_CONTROL_URL@#http://$TV_IP:9197/upnp/control/AVTransport1#" \
  deploy/sendtv-relay.container > "$HOME/.config/containers/systemd/sendtv-relay.container"
systemctl --user daemon-reload
systemctl --user restart sendtv-relay.service
for _ in 1 2 3 4 5; do
  curl -fsS "http://$LAN_IP:$HOST_PORT/healthz" >/dev/null 2>&1 && { echo "relay is up on port $HOST_PORT"; break; }
  sleep 1
done
echo "Token file: $TOKEN_FILE"
