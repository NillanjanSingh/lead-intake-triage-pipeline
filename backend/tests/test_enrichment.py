import asyncio

import dns.exception
import dns.resolver
import httpx

from app.services.enrichment import (
    check_email_domain, email_domain, enrich, extract_title, is_live_status, normalize_domain,
)

PUBLIC = "93.184.216.34"


def run(coro):
    return asyncio.run(coro)


class FakeDNS:
    """records: {(name, rtype): result}; result may be a list or an exception class."""
    def __init__(self, records):
        self.records, self.lifetime = records, None

    async def resolve(self, name, rtype):
        r = self.records.get((name, rtype), dns.resolver.NXDOMAIN)
        if isinstance(r, type) and issubclass(r, Exception):
            raise r()
        return r


async def public_resolver(host, port):
    return {"private.test": ["10.0.0.5"]}.get(host, [PUBLIC])


def client_for(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)


def do_enrich(extracted, handler=lambda r: httpx.Response(200, text="<title>Acme</title>"), dns_records=None):
    dns_records = dns_records if dns_records is not None else {("acme.io", "MX"): ["mx"]}

    async def go():
        async with client_for(handler) as c:
            return await enrich(extracted, client=c, dns_resolver=FakeDNS(dns_records), ssrf_resolver=public_resolver)
    return run(go())


# --- helpers --------------------------------------------------------------

def test_email_domain_parsing():
    assert email_domain("Neha@FreightPulse.com") == "freightpulse.com"
    assert email_domain("not-an-email") is None and email_domain(None) is None


def test_normalize_domain():
    assert normalize_domain("https://www.FreightPulse.com/about?x=1") == "www.freightpulse.com"
    assert normalize_domain("northstar.ai") == "northstar.ai"
    for bad in ("localhost", "not a domain", "", None, "http://", "a..b"):
        assert normalize_domain(bad) is None


def test_extract_title():
    assert extract_title(b"<html><TITLE>\n  Fast &amp; Co \n</TITLE></html>") == "Fast & Co"
    assert extract_title(b"<html>no title</html>") is None
    assert extract_title(b"<title></title>") is None


def test_live_status_rules():
    assert is_live_status(200) and is_live_status(301) and is_live_status(403) and is_live_status(429)
    assert not is_live_status(404) and not is_live_status(500)


# --- DNS ------------------------------------------------------------------

def test_mx_record_makes_domain_valid():
    ok, errs = run(check_email_domain("acme.io", FakeDNS({("acme.io", "MX"): ["mx"]})))
    assert ok and not errs


def test_no_mx_falls_back_to_a_record():
    ok, _ = run(check_email_domain("acme.io", FakeDNS({("acme.io", "MX"): dns.resolver.NoAnswer, ("acme.io", "A"): ["1.2.3.4"]})))
    assert ok


def test_nxdomain_is_invalid():
    ok, errs = run(check_email_domain("dead.example", FakeDNS({})))
    assert not ok and "NXDOMAIN" in errs[0]


def test_dns_timeout_recorded_not_raised():
    ok, errs = run(check_email_domain("slow.io", FakeDNS({("slow.io", "MX"): dns.exception.Timeout})))
    assert not ok and "timed out" in errs[0]


def test_domain_without_any_records_invalid():
    ok, errs = run(check_email_domain("empty.io", FakeDNS({("empty.io", "MX"): dns.resolver.NoAnswer})))
    assert not ok and "no MX" in errs[0]


# --- full enrichment --------------------------------------------------------

def test_happy_path_business_email():
    r = do_enrich({"email": "a@acme.io", "company_domain": "acme.io"})
    assert r == {"domain_valid": True, "is_free_email": False, "website_live": True,
                 "website_status_code": 200, "website_title": "Acme", "enrichment_errors": []}


def test_website_inferred_from_business_email_domain():
    r = do_enrich({"email": "a@acme.io", "company_domain": None})
    assert r["website_live"] and r["website_title"] == "Acme"


def test_free_email_without_company_domain_skips_site():
    r = do_enrich({"email": "doc@gmail.com"}, dns_records={("gmail.com", "MX"): ["mx"]})
    assert r["is_free_email"] and r["domain_valid"] and not r["website_live"]
    assert any("skipped" in e for e in r["enrichment_errors"])


def test_free_email_with_live_company_site():
    r = do_enrich({"email": "x@gmail.com", "company_domain": "acme.io"}, dns_records={("gmail.com", "MX"): ["mx"]})
    assert r["is_free_email"] and r["website_live"]


def test_dead_domain_and_unreachable_site_degrade_gracefully():
    def boom(req):
        raise httpx.ConnectError("refused")
    r = do_enrich({"email": "a@dead.example", "company_domain": "dead.example"}, handler=boom, dns_records={})
    assert not r["domain_valid"] and not r["website_live"] and r["website_status_code"] is None
    assert len(r["enrichment_errors"]) >= 2


def test_https_failure_falls_back_to_http():
    def handler(req):
        if req.url.scheme == "https":
            raise httpx.ConnectError("tls")
        return httpx.Response(200, text="<title>Plain</title>")
    assert do_enrich({"email": "a@acme.io", "company_domain": "acme.io"}, handler=handler)["website_title"] == "Plain"


def test_404_site_is_not_live_but_status_captured():
    r = do_enrich({"email": "a@acme.io", "company_domain": "acme.io"}, handler=lambda q: httpx.Response(404))
    assert not r["website_live"] and r["website_status_code"] == 404


def test_bot_blocked_403_counts_as_live():
    r = do_enrich({"email": "a@acme.io", "company_domain": "acme.io"}, handler=lambda q: httpx.Response(403))
    assert r["website_live"] and r["website_status_code"] == 403


def test_private_company_domain_is_blocked_by_ssrf_guard():
    r = do_enrich({"email": "a@acme.io", "company_domain": "private.test"})
    assert not r["website_live"] and any("blocked" in e for e in r["enrichment_errors"])


def test_ip_literal_company_domain_rejected_as_invalid_host():
    r = do_enrich({"email": "a@acme.io", "company_domain": "169.254.169.254"})
    assert any("not a valid hostname" in e for e in r["enrichment_errors"])


def test_malformed_email_recorded():
    r = do_enrich({"email": "nope", "company_domain": "acme.io"})
    assert any("malformed" in e for e in r["enrichment_errors"]) and not r["domain_valid"]


def test_empty_and_none_input_never_raise():
    for x in (None, {}, {"email": None, "company_domain": None}):
        r = do_enrich(x)
        assert set(r) == {"domain_valid", "is_free_email", "website_live", "website_status_code",
                          "website_title", "enrichment_errors"}


def test_slow_site_times_out_cleanly(monkeypatch):
    import app.services.enrichment as m
    monkeypatch.setattr(m, "WEBSITE_TIMEOUT", 0.1)

    async def slow(request):
        await asyncio.sleep(1)
        return httpx.Response(200)
    r = do_enrich({"email": "a@acme.io", "company_domain": "acme.io"}, handler=slow)
    assert not r["website_live"] and any("timed out" in e for e in r["enrichment_errors"])


def test_dead_dns_name_reported_as_not_resolving_not_blocked():
    async def nx(host, port):
        from app.services.ssrf import HostNotResolvableError
        raise HostNotResolvableError("nope")

    async def go():
        async with client_for(lambda r: httpx.Response(200)) as c:
            return await enrich({"email": "a@gone.io", "company_domain": "gone.io"}, client=c,
                                dns_resolver=FakeDNS({}), ssrf_resolver=nx)
    errs = run(go())["enrichment_errors"]
    assert any("does not resolve" in e for e in errs) and not any("blocked" in e for e in errs)


def test_parked_domain_redirecting_to_unreachable_host_counts_as_answered():
    def handler(req):
        if req.url.host == "acme.io":
            return httpx.Response(302, headers={"location": "https://parking.test/"})
        raise httpx.ConnectError("reset")
    r = do_enrich({"email": "a@acme.io", "company_domain": "acme.io"}, handler=handler)
    assert r["website_status_code"] == 302 and r["website_live"]
    assert any("unreachable" in e for e in r["enrichment_errors"])
