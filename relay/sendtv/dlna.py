"""Minimal UPnP AVTransport client for the TV's DLNA renderer."""
from __future__ import annotations

import re
from typing import Protocol
from xml.sax.saxutils import escape

import aiohttp

AVT = "urn:schemas-upnp-org:service:AVTransport:1"


class Renderer(Protocol):
    async def play_url(self, url: str, mime: str, title: str) -> None: ...
    async def pause(self) -> None: ...
    async def resume(self) -> None: ...
    async def stop(self) -> None: ...
    async def status(self) -> dict: ...


class DlnaError(RuntimeError):
    pass


def didl(url: str, mime: str, title: str) -> str:
    return (
        '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
        '<item id="0" parentID="-1" restricted="1">'
        f"<dc:title>{escape(title)}</dc:title>"
        "<upnp:class>object.item.videoItem</upnp:class>"
        f'<res protocolInfo="http-get:*:{escape(mime)}:*">{escape(url)}</res>'
        "</item></DIDL-Lite>"
    )


def _envelope(action: str, args: dict[str, str]) -> str:
    body = "".join(f"<{k}>{escape(v)}</{k}>" for k, v in args.items())
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
        f'<u:{action} xmlns:u="{AVT}">{body}</u:{action}>'
        "</s:Body></s:Envelope>"
    )


def _field(xml: str, name: str) -> str:
    m = re.search(rf"<{name}>([^<]*)</{name}>", xml)
    return m.group(1) if m else ""


def _hms(value: str) -> float:
    try:
        h, m, s = value.split(":")
        return int(h) * 3600 + int(m) * 60 + float(s)
    except ValueError:
        return 0.0


class DlnaRenderer:
    def __init__(self, control_url: str, session: aiohttp.ClientSession) -> None:
        self.control_url = control_url
        self._http = session

    async def _call(self, action: str, **args: str) -> str:
        payload = {"InstanceID": "0", **args}
        async with self._http.post(
            self.control_url,
            data=_envelope(action, payload).encode(),
            headers={
                "Content-Type": 'text/xml; charset="utf-8"',
                "SOAPAction": f'"{AVT}#{action}"',
            },
            timeout=aiohttp.ClientTimeout(total=10),
        ) as r:
            text = await r.text()
            if r.status != 200:
                raise DlnaError(f"{action} failed: HTTP {r.status} {_field(text, 'errorDescription')}")
            return text

    async def play_url(self, url: str, mime: str, title: str) -> None:
        try:
            await self._call("Stop")
        except (DlnaError, aiohttp.ClientError):
            pass  # nothing was playing
        await self._call(
            "SetAVTransportURI", CurrentURI=url, CurrentURIMetaData=didl(url, mime, title)
        )
        await self._call("Play", Speed="1")

    async def pause(self) -> None:
        await self._call("Pause")

    async def resume(self) -> None:
        await self._call("Play", Speed="1")

    async def stop(self) -> None:
        await self._call("Stop")

    async def status(self) -> dict:
        info = await self._call("GetTransportInfo")
        pos = await self._call("GetPositionInfo")
        return {
            "state": _field(info, "CurrentTransportState"),
            "position": _hms(_field(pos, "RelTime")),
            "duration": _hms(_field(pos, "TrackDuration")),
        }
