"""Live enrichment: real DNS and HTTP lookups, never mocked, never raises.

Produces the `enrichment` object of the API contract. Every failure becomes a
string in `enrichment_errors`; the pipeline always continues.
"""
import asyncio
import html
import re

import dns.asyncresolver
import dns.exception
import dns.resolver
import httpx

from app.services.ssrf import HostNotResolvableError, UnsafeURLError, safe_get

DNS_TIMEOUT = 4.0
WEBSITE_TIMEOUT = 5.0
USER_AGENT = "Mozilla/5.0 (compatible; LeadTriageBot/1.0)"

FREE_EMAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.in", "yahoo.co.uk", "ymail.com",
    "outlook.com", "hotmail.com", "live.com", "msn.com", "icloud.com", "me.com", "mac.com",
    "aol.com", "proton.me", "protonmail.com", "pm.me", "gmx.com", "gmx.net", "mail.com",
    "yandex.com", "zoho.com", "rediffmail.com", "tutanota.com", "fastmail.com",
}

_EMAIL_RE = re.compile(r"^[^@\s]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})$")
_HOST_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)

# Responses that prove a site exists even though it refuses our bot.
_LIVE_BUT_BLOCKED = {401, 403, 429}


def email_domain(email: str | None) -> str | None:
    if not email:
        return None
    m = _EMAIL_RE.match(email.strip())
    return m.group(1).lower() if m else None


def normalize_domain(value: str | None) -> str | None:
    """'https://www.Foo.com/path' -> 'www.foo.com'; None if not a plausible hostname."""
    if not value:
        return None
    v = value.strip().lower()
    v = re.sub(r"^[a-z][a-z0-9+.-]*://", "", v)
    v = v.split("/")[0].split("?")[0].split("#")[0].split(":")[0].rstrip(".")
    return v if _HOST_RE.match(v) else None


def extract_title(body: bytes) -> str | None:
    m = _TITLE_RE.search(body.decode("utf-8", errors="replace"))
    if not m:
        return None
    title = re.sub(r"\s+", " ", html.unescape(m.group(1))).strip()
    return title[:200] or None


def is_live_status(status: int) -> bool:
    return status < 400 or status in _LIVE_BUT_BLOCKED


async def check_email_domain(domain: str, resolver=None) -> tuple[bool, list[str]]:
    """Valid if the domain has MX records, or (RFC 5321 fallback) an A/AAAA record."""
    resolver = resolver or dns.asyncresolver.Resolver()
    resolver.lifetime = DNS_TIMEOUT
    errors: list[str] = []
    try:
        answer = await resolver.resolve(domain, "MX")
        if len(answer) > 0:
            return True, errors
    except dns.resolver.NXDOMAIN:
        return False, [f"Email domain {domain} does not exist (NXDOMAIN)"]
    except dns.resolver.NoAnswer:
        pass  # no MX; try address records below
    except dns.exception.Timeout:
        return False, [f"DNS lookup for {domain} timed out"]
    except Exception as e:  # NoNameservers, malformed names, ...
        return False, [f"DNS lookup for {domain} failed: {type(e).__name__}"]

    for rtype in ("A", "AAAA"):
        try:
            if len(await resolver.resolve(domain, rtype)) > 0:
                return True, errors
        except dns.exception.Timeout:
            return False, [f"DNS lookup for {domain} timed out"]
        except Exception:
            continue
    return False, [f"Email domain {domain} has no MX or address records"]


async def check_website(domain: str, client: httpx.AsyncClient, ssrf_resolver=None) -> dict:
    """Fetch https then http (SSRF-guarded). Returns live/status/title/errors."""
    result = {"website_live": False, "website_status_code": None, "website_title": None, "errors": []}
    kwargs = {"resolver": ssrf_resolver} if ssrf_resolver else {}
    try:
        async with asyncio.timeout(WEBSITE_TIMEOUT):  # one budget for both attempts
            for scheme in ("https", "http"):
                try:
                    resp = await safe_get(client, f"{scheme}://{domain}/", total_timeout=WEBSITE_TIMEOUT, **kwargs)
                except HostNotResolvableError:
                    result["errors"].append(f"Website domain {domain} does not resolve")
                    return result
                except UnsafeURLError as e:
                    result["errors"].append(f"Website check blocked: {e}")
                    return result
                except httpx.HTTPError as e:
                    result["errors"].append(f"{scheme}://{domain} unreachable: {type(e).__name__}")
                    continue  # fall back to the other scheme
                result["website_status_code"] = resp.status_code
                result["website_live"] = is_live_status(resp.status_code)
                result["website_title"] = extract_title(resp.body)
                if resp.note:
                    result["errors"].append(resp.note)
                if not result["website_live"]:
                    result["errors"].append(f"{resp.final_url} returned HTTP {resp.status_code}")
                return result
    except TimeoutError:
        result["errors"].append(f"Website check for {domain} timed out after {WEBSITE_TIMEOUT:.0f}s")
    return result


async def enrich(
    extracted: dict | None,
    *,
    client: httpx.AsyncClient | None = None,
    dns_resolver=None,
    ssrf_resolver=None,
) -> dict:
    out = {
        "domain_valid": False,
        "is_free_email": False,
        "website_live": False,
        "website_status_code": None,
        "website_title": None,
        "enrichment_errors": [],
    }
    errors: list[str] = out["enrichment_errors"]
    extracted = extracted or {}
    own_client = client is None
    if own_client:
        client = httpx.AsyncClient(
            follow_redirects=False, timeout=WEBSITE_TIMEOUT, headers={"User-Agent": USER_AGENT}
        )
    try:
        e_domain = email_domain(extracted.get("email"))
        if extracted.get("email") and not e_domain:
            errors.append(f"Email address is malformed: {extracted.get('email')!r}")
        out["is_free_email"] = e_domain in FREE_EMAIL_DOMAINS if e_domain else False

        # Website to check: the stated company domain, else a business email's domain.
        site = normalize_domain(extracted.get("company_domain"))
        if extracted.get("company_domain") and not site:
            errors.append(f"Company domain is not a valid hostname: {extracted.get('company_domain')!r}")
        if not site and e_domain and not out["is_free_email"]:
            site = e_domain
        if not site:
            errors.append("No company domain available; website check skipped")

        async def email_task():
            if not e_domain:
                return False, (["No email domain to verify"] if not extracted.get("email") else [])
            return await check_email_domain(e_domain, dns_resolver)

        async def site_task():
            if not site:
                return None
            return await check_website(site, client, ssrf_resolver)

        email_res, site_res = await asyncio.gather(email_task(), site_task(), return_exceptions=True)

        if isinstance(email_res, Exception):
            errors.append(f"Email verification crashed: {type(email_res).__name__}")
        else:
            out["domain_valid"], email_errors = email_res
            errors.extend(email_errors)
        if isinstance(site_res, Exception):
            errors.append(f"Website check crashed: {type(site_res).__name__}")
        elif site_res:
            out["website_live"] = site_res["website_live"]
            out["website_status_code"] = site_res["website_status_code"]
            out["website_title"] = site_res["website_title"]
            errors.extend(site_res["errors"])
    except Exception as e:  # last-resort guard: enrichment must never raise
        errors.append(f"Enrichment failed unexpectedly: {type(e).__name__}")
    finally:
        if own_client:
            await client.aclose()
    return out
