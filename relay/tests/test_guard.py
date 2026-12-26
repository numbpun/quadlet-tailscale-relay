import pytest

from conftest import run
from sendtv.guard import BlockedAddress, GuardResolver, check_url, is_blocked_ip


@pytest.mark.parametrize("ip", [
    "127.0.0.1", "10.0.0.5", "192.168.1.153", "172.16.3.4", "169.254.1.1", "100.101.102.103",
    "0.0.0.0", "224.0.0.1", "::1", "fd7a:115c:a1e0::1", "fe80::1", "::ffff:192.168.1.1", "::ffff:127.0.0.1",
])
def test_blocks_home_and_special_addresses(ip):
    assert is_blocked_ip(ip)


@pytest.mark.parametrize("ip", ["8.8.8.8", "104.16.1.1", "2606:4700::1111"])
def test_allows_public_addresses(ip):
    assert not is_blocked_ip(ip)


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8123/api/states", "http://192.168.1.153:9197/dmr", "http://[::1]/",
    "http://localhost/x", "http://halo.local/x", "file:///etc/passwd", "ftp://example.com/a",
    "http://100.101.102.103:8765/api/play", "http://amd-halo.tailnet.ts.net/",
])
def test_check_url_rejects(url):
    with pytest.raises(BlockedAddress):
        check_url(url)


def test_check_url_accepts_public_name():
    check_url("https://cdn.example.com/video/master.m3u8")


@run
async def test_resolver_rejects_name_that_resolves_to_loopback():
    r = GuardResolver()
    try:
        with pytest.raises(BlockedAddress):
            await r.resolve("localhost", 80)
    finally:
        await r.close()
