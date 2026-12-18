"""Fetch and parse eurocontrol.int sitemaps, library listings and publication pages."""
import datetime
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from urllib.parse import quote_plus, urljoin, urlsplit
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

BASE = "https://www.eurocontrol.int"
SITEMAP_URL = f"{BASE}/sitemap.xml"
SITEMAP_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
USER_AGENT = "aiu-portal-pubsync (+https://ansperformance.eu)"
TIMEOUT = 30
ATTEMPTS = 3
BACKOFF = 5
MIN_INTERVAL = 1.0
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_REDIRECTS = 3
BRUSSELS = ZoneInfo("Europe/Brussels")

_last_request = 0.0


class ListingParseError(Exception):
    pass


class ChallengeError(Exception):
    """The site answered with a Cloudflare bot challenge instead of the page."""


@dataclass(frozen=True)
class ListingEntry:
    url: str
    title: str


@dataclass(frozen=True)
class SitemapEntry:
    url: str
    lastmod: datetime.datetime | None


@dataclass(frozen=True)
class Publication:
    url: str
    title: str
    published: datetime.date
    description: str | None
    image_url: str | None
    heading: str = ""  # the page's <h1>, worded as on library listings (og:title can be shorter)
    products: frozenset[str] = frozenset()  # ids of the "Product type" links, e.g. {"805"}


def normalize_url(url: str) -> str:
    """Canonical absolute eurocontrol.int URL; anything else is returned unchanged."""
    if url.startswith("/publication/"):
        url = BASE + url
    parts = urlsplit(url)
    if parts.hostname != "www.eurocontrol.int":
        return url
    return f"{BASE}{parts.path.rstrip('/')}"


def _get(url: str, **kwargs) -> requests.Response:
    """GET with the shared User-Agent, rate limit and retry policy."""
    global _last_request
    for attempt in range(1, ATTEMPTS + 1):
        wait = MIN_INTERVAL - (time.monotonic() - _last_request)
        if wait > 0:
            time.sleep(wait)
        _last_request = time.monotonic()
        try:
            resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT, **kwargs)
            if resp.headers.get("cf-mitigated") == "challenge":
                # Not a RequestException, so it is not retried: asking again gets the same answer.
                raise ChallengeError(f"blocked by a Cloudflare bot challenge: {url}")
            resp.raise_for_status()
            return resp
        except requests.RequestException:
            if attempt == ATTEMPTS:
                raise
            time.sleep(BACKOFF)
    raise AssertionError("unreachable")


def fetch(url: str) -> str:
    return _get(url).text


def is_site_url(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme == "https" and parts.hostname == "www.eurocontrol.int"


IMAGE_EXTENSIONS = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}


def fetch_image(url: str) -> tuple[bytes, str]:
    """Download an image from eurocontrol.int only; return its bytes and file extension.

    Redirects are followed manually and must stay on the site; the body must be
    served as one of IMAGE_EXTENSIONS' types and be at most MAX_IMAGE_BYTES.
    """
    for _ in range(MAX_REDIRECTS + 1):
        if not is_site_url(url):
            raise ValueError(f"refusing to download from {url}")
        resp = _get(url, allow_redirects=False, stream=True)
        try:
            if resp.is_redirect:
                url = urljoin(url, resp.headers.get("Location", ""))
                continue
            content_type = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
            ext = IMAGE_EXTENSIONS.get(content_type)
            if ext is None:
                raise ValueError(f"unsupported image type {content_type!r} from {url}")
            body = bytearray()
            for chunk in resp.iter_content(65536):
                body += chunk
                if len(body) > MAX_IMAGE_BYTES:
                    raise ValueError(f"image at {url} exceeds {MAX_IMAGE_BYTES} bytes")
            return bytes(body), ext
        finally:
            resp.close()
    raise ValueError("too many redirects")


def listing_url(source: str) -> str:
    kind, _, value = source.partition(":")
    if kind == "product":
        return f"{BASE}/library/search?f%5B0%5D=product%3A{value}"
    if kind == "keywords":
        # Keyword searches are always relevance-sorted (the site rewrites any sort_by back
        # to search_api_relevance), so fetch the largest page it offers instead.
        return f"{BASE}/library/search?keywords={quote_plus(value)}&items_per_page=50"
    raise ValueError(f"unknown source: {source!r}")


def parse_listing(html: str) -> list[ListingEntry]:
    soup = BeautifulSoup(html, "html.parser")
    seen: set[str] = set()
    entries: list[ListingEntry] = []
    for a in soup.find_all("a", href=True):
        if not a["href"].startswith("/publication/"):
            continue
        title = a.get_text(strip=True)
        url = normalize_url(a["href"])
        if not title or url in seen:
            continue
        seen.add(url)
        entries.append(ListingEntry(url, title))
    if not entries:
        raise ListingParseError("no publication links found in listing")
    return entries


def parse_sitemap(xml: str) -> tuple[list[str], list[SitemapEntry]]:
    """Child sitemap URLs of a sitemap index, and page entries of a URL set."""
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as e:
        raise ListingParseError(f"sitemap is not XML: {e}") from None
    if root.tag == f"{SITEMAP_NS}sitemapindex":
        return [loc.text.strip() for loc in root.iter(f"{SITEMAP_NS}loc") if loc.text], []
    if root.tag != f"{SITEMAP_NS}urlset":
        raise ListingParseError(f"unexpected sitemap root element {root.tag!r}")
    entries = []
    for url in root.iter(f"{SITEMAP_NS}url"):
        loc = (url.findtext(f"{SITEMAP_NS}loc") or "").strip()
        lastmod = (url.findtext(f"{SITEMAP_NS}lastmod") or "").strip()
        if loc:
            entries.append(SitemapEntry(loc, datetime.datetime.fromisoformat(lastmod) if lastmod else None))
    return [], entries


PRODUCT_RE = re.compile(r"product%3A(\d+)")


def _meta(soup: BeautifulSoup, prop: str) -> str | None:
    tag = soup.find("meta", attrs={"property": prop})
    content = tag.get("content", "").strip() if tag else ""
    return content or None


def parse_publication(html: str, url: str) -> Publication:
    soup = BeautifulSoup(html, "html.parser")
    time_tag = soup.find("time", class_="datetime", attrs={"datetime": True})
    if time_tag is None:
        raise ValueError(f"no publication date found in {url}")
    stamp = datetime.datetime.fromisoformat(time_tag["datetime"].replace("Z", "+00:00"))
    h1 = soup.find("h1")
    products = frozenset(m.group(1) for a in soup.select(".field--name-field-product a[href]")
                         if (m := PRODUCT_RE.search(a["href"])))
    return Publication(
        url=url,
        title=_meta(soup, "og:title") or "",
        published=stamp.astimezone(BRUSSELS).date(),
        description=_meta(soup, "og:description"),
        image_url=_meta(soup, "og:image"),
        heading=" ".join(h1.get_text(" ").split()) if h1 else "",
        products=products,
    )


def format_date(d: datetime.date) -> str:
    return f"{d.day} {d:%B %Y}"
