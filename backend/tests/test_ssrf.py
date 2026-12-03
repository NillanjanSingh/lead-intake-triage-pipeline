import asyncio

import httpx
import pytest

from app.services.ssrf import UnsafeURLError, assert_safe_url, is_blocked_ip, safe_get

PUBLIC = "93.184.216.34"


def run(coro):
    return asyncio.run(coro)


def resolver_for(mapping):
    async def resolver(host, port):
        return mapping[host]
    return resolver


# --- IP classification ----------------------------------------------------

@pytest.mark.parametrize("ip", [
    "127.0.0.1", "127.255.255.254", "10.0.0.1", "10.255.255.255", "172.16.0.1", "172.31.255.255",
    "192.168.1.1", "169.254.169.254", "0.0.0.0", "100.64.0.1", "224.0.0.1", "240.0.0.1",
    "::1", "::", "fc00::1", "fd12:3456::1", "fe80::1", "ff02::1",
    "::ffff:127.0.0.1", "::ffff:10.0.0.1", "::ffff:169.254.169.254",
    "64:ff9b::7f00:1", "2002:7f00:1::1",
])
def test_blocked_ips(ip):
    assert is_blocked_ip(ip)


@pytest.mark.parametrize("ip", [PUBLIC, "8.8.8.8", "1.1.1.1", "172.15.0.1", "172.32.0.1", "2606:4700:4700::1111"])
def test_public_ips_allowed(ip):
    assert not is_blocked_ip(ip)


# --- URL validation -------------------------------------------------------

@pytest.mark.parametrize("url", [
    "file:///etc/passwd", "ftp://example.com/", "gopher://example.com/", "javascript:alert(1)",
    "//example.com/", "example.com", "",
])
def test_bad_schemes_rejected(url):
    with pytest.raises(UnsafeURLError):
        run(assert_safe_url(url, resolver_for({"example.com": [PUBLIC]})))


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/", "http://localhost/", "http://[::1]/", "http://169.254.169.254/latest/meta-data/",
    "http://10.0.0.5/admin", "http://192.168.0.1/", "http://[::ffff:127.0.0.1]/",
    "http://2130706433/",   # decimal form of 127.0.0.1
    "http://0x7f.1/",       # hex/short form
    "http://0/",
])
def test_private_targets_rejected_with_real_resolver(url):
    # Uses the real getaddrinfo: tricky IP spellings must still be caught.
    with pytest.raises(UnsafeURLError):
        run(assert_safe_url(url))


def test_credentials_and_ports_rejected():
    r = resolver_for({"example.com": [PUBLIC]})
    for url in ("http://user:pw@example.com/", "http://example.com:22/", "http://example.com:6379/"):
        with pytest.raises(UnsafeURLError):
            run(assert_safe_url(url, r))


def test_hostname_resolving_to_private_rejected():
    with pytest.raises(UnsafeURLError, match="blocked"):
        run(assert_safe_url("http://evil.test/", resolver_for({"evil.test": ["10.0.0.9"]})))


def test_mixed_public_and_private_records_rejected():
    with pytest.raises(UnsafeURLError):
        run(assert_safe_url("http://mixed.test/", resolver_for({"mixed.test": [PUBLIC, "127.0.0.1"]})))


def test_unresolvable_host_rejected():
    async def failing(host, port):
        raise UnsafeURLError("DNS resolution failed")
    with pytest.raises(UnsafeURLError):
        run(assert_safe_url("http://nope.test/", failing))


def test_public_https_and_http_allowed():
    r = resolver_for({"example.com": [PUBLIC]})
    run(assert_safe_url("https://example.com/", r))
    run(assert_safe_url("http://example.com:80/path?q=1", r))


# --- guarded fetch with redirects -----------------------------------------

def client_with(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)


R = resolver_for({"good.test": [PUBLIC], "evil.test": ["10.0.0.9"], "other.test": [PUBLIC]})


def test_fetch_ok():
    async def go():
        async with client_with(lambda req: httpx.Response(200, text="<title>Hi</title>")) as c:
            return await safe_get(c, "http://good.test/", resolver=R)
    res = run(go())
    assert res.status_code == 200 and b"Hi" in res.body and not res.truncated


def test_redirect_to_metadata_ip_blocked():
    def handler(req):
        return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data/"})

    async def go():
        async with client_with(handler) as c:
            await safe_get(c, "http://good.test/", resolver=R)
    with pytest.raises(UnsafeURLError):
        run(go())


def test_redirect_to_hostname_resolving_private_blocked():
    def handler(req):
        return httpx.Response(301, headers={"location": "http://evil.test/"})

    async def go():
        async with client_with(handler) as c:
            await safe_get(c, "http://good.test/", resolver=R)
    with pytest.raises(UnsafeURLError):
        run(go())


def test_redirect_to_file_scheme_blocked():
    async def go():
        async with client_with(lambda req: httpx.Response(302, headers={"location": "file:///etc/passwd"})) as c:
            await safe_get(c, "http://good.test/", resolver=R)
    with pytest.raises(UnsafeURLError):
        run(go())


def test_safe_redirect_followed_and_relative_location_resolved():
    def handler(req):
        if req.url.host == "good.test" and req.url.path == "/":
            return httpx.Response(301, headers={"location": "http://other.test/landing"})
        return httpx.Response(200, text="landed")

    async def go():
        async with client_with(handler) as c:
            return await safe_get(c, "http://good.test/", resolver=R)
    res = run(go())
    assert res.status_code == 200 and res.final_url == "http://other.test/landing"


def test_redirect_loop_stops():
    async def go():
        async with client_with(lambda req: httpx.Response(302, headers={"location": "http://good.test/"})) as c:
            await safe_get(c, "http://good.test/", resolver=R, max_redirects=3)
    with pytest.raises(UnsafeURLError, match="Too many redirects"):
        run(go())


def test_response_size_capped():
    async def go():
        async with client_with(lambda req: httpx.Response(200, content=b"a" * 10_000)) as c:
            return await safe_get(c, "http://good.test/", resolver=R, max_bytes=1000)
    res = run(go())
    assert len(res.body) == 1000 and res.truncated


def test_total_timeout():
    async def slow(request):
        await asyncio.sleep(1)
        return httpx.Response(200)

    async def go():
        async with client_with(slow) as c:
            await safe_get(c, "http://good.test/", resolver=R, total_timeout=0.1)
    with pytest.raises(TimeoutError):
        run(go())


def test_unreachable_redirect_target_reports_the_redirect_not_a_failure():
    def handler(req):
        if req.url.host == "good.test":
            return httpx.Response(302, headers={"location": "http://other.test/x"})
        raise httpx.ConnectError("reset")

    async def go():
        async with client_with(handler) as c:
            return await safe_get(c, "http://good.test/", resolver=R)
    res = run(go())
    assert res.status_code == 302 and res.final_url == "http://good.test/" and "unreachable" in res.note


def test_first_hop_connect_error_still_raises():
    def handler(req):
        raise httpx.ConnectError("refused")

    async def go():
        async with client_with(handler) as c:
            await safe_get(c, "http://good.test/", resolver=R)
    with pytest.raises(httpx.ConnectError):
        run(go())
