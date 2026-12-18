"""Sync engine: find publications missing from data/pub_*.yml and add them."""
import html
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

from . import eurocontrol, store
from .series import SERIES, Series, group_year, render_title

REPO_ROOT = Path(__file__).resolve().parents[2]
STATFOR_FILES = ["pub_statfor_2year", "pub_statfor_forecast7", "pub_statfor_outlook", "pub_statfor_update"]
STATFOR_SOURCE = "product:801"
SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,150}")
RECENT_DAYS = 60  # how far back sitemap discovery looks; covers weeks of missed runs

# A listing gives a source's ("product:805", "keywords:PRC Observer") publications, newest first.
Listing = Callable[[str], list[eurocontrol.ListingEntry]]


@dataclass
class NewItem:
    series_key: str
    year: int
    item: dict
    image_url: str | None  # set if the page has a usable og:image
    image_path: str | None = None  # repo-relative path the image is saved to, once downloaded


@dataclass
class SeriesResult:
    key: str
    added: list[NewItem] = field(default_factory=list)
    error: str | None = None
    notes: list[str] = field(default_factory=list)  # e.g. why an item has no image


def _slug(url: str) -> str:
    return url.rstrip("/").rsplit("/", 1)[-1]


def library_listing(fetch: Callable[[str], str]) -> Listing:
    """Listings from the site's library search (behind a Cloudflare challenge since Dec 2026)."""
    return lambda source: eurocontrol.parse_listing(fetch(eurocontrol.listing_url(source)))


def sitemap_listing(fetch: Callable[[str], str], today: date | None = None,
                    days: int = RECENT_DAYS) -> Listing:
    """Listings rebuilt from sitemap.xml and the publication pages themselves.

    Every publication page modified in the last `days` days is fetched once; those published
    in that window are grouped by their "Product type" links (product sources) or by their
    heading (keyword sources).
    """
    since = (today or date.today()) - timedelta(days=days)
    children, entries = eurocontrol.parse_sitemap(fetch(eurocontrol.SITEMAP_URL))
    for child in children:
        if not eurocontrol.is_site_url(child):
            raise ValueError(f"refusing sitemap outside the site: {child}")
        entries += eurocontrol.parse_sitemap(fetch(child))[1]
    pubs: dict[str, eurocontrol.Publication] = {}
    for entry in entries:
        url = eurocontrol.normalize_url(entry.url)
        if (not url.startswith(f"{eurocontrol.BASE}/publication/") or url in pubs
                or entry.lastmod is None or entry.lastmod.date() < since):
            continue
        pub = eurocontrol.parse_publication(fetch(url), url)
        if pub.published >= since and pub.heading:
            pubs[url] = pub
    if not pubs:
        raise eurocontrol.ListingParseError(
            f"no publications from the last {days} days found via {eurocontrol.SITEMAP_URL}")
    newest_first = sorted(pubs.values(), key=lambda p: (p.published, p.url), reverse=True)

    def listing(source: str) -> list[eurocontrol.ListingEntry]:
        kind, _, value = source.partition(":")
        if kind == "product":
            hits = [p for p in newest_first if value in p.products]
        elif kind == "keywords":
            hits = [p for p in newest_first if value.casefold() in p.heading.casefold()]
        else:
            raise ValueError(f"unknown source: {source!r}")
        return [eurocontrol.ListingEntry(p.url, p.heading) for p in hits]

    return listing


def make_listing(fetch: Callable[[str], str], source: str = "sitemap") -> Listing:
    """The listing for `source` ("sitemap" or "library"), built on first use and memoized."""
    build = {"sitemap": sitemap_listing, "library": library_listing}[source]
    built: list = []

    def listing(src: str) -> list[eurocontrol.ListingEntry]:
        if not built:
            try:
                built.append(memoized(build(fetch)))
            except Exception as e:
                built.append(e)
        if isinstance(built[0], Exception):
            raise built[0]
        return built[0](src)

    return listing


def find_new(series: Series | Sequence[Series], data, fetch: Callable[[str], str],
             max_new: int = 5, listing: Listing | None = None) -> SeriesResult:
    """New publications for one data file, oldest first.

    `series` may be several rows sharing a key; for each listing entry every
    row is tried and the first whose include pattern matches wins.
    """
    rows = [series] if isinstance(series, Series) else list(series)
    listing = listing or library_listing(fetch)
    key = rows[0].key
    known = store.known_urls(data)
    titles = [str(i["title"]) for g in data["years"] for i in g["items"]]

    found: list[tuple[Series, str, eurocontrol.ListingEntry]] = []
    seen: set[str] = set()
    for source in dict.fromkeys(r.source for r in rows):
        for entry in listing(source):
            if entry.url in known or entry.url in seen:
                continue
            for row in rows:
                title = render_title(row, entry, titles)
                if title is not None:
                    seen.add(entry.url)
                    found.append((row, title, entry))
                    break
    if len(found) > max_new:
        return SeriesResult(key, [], f"{len(found)} new items exceeds max_new={max_new}; skipped")

    added: list[NewItem] = []
    notes: list[str] = []
    for row, _, entry in reversed(found):  # oldest first (listing is newest first)
        # Recompute so numbered titles (#n) count items added earlier in this run.
        title = render_title(row, entry, titles)
        pub = eurocontrol.parse_publication(fetch(entry.url), entry.url)
        item: dict = {"title": title, "date": eurocontrol.format_date(pub.published)}
        # Scraped text is rendered unescaped (safeHTML) by the layout, so escape it here.
        description = row.description or (
            html.escape(pub.description, quote=False) if pub.description else None)
        if description:
            item["description"] = description
        item["url"] = entry.url
        item["external"] = True  # the image, once downloaded, goes before this (see _with_image)
        image_url = None
        if row.images:
            slug = _slug(entry.url)
            if not pub.image_url:
                notes.append(f"{title}: no image (page has no og:image)")
            elif not eurocontrol.is_site_url(pub.image_url):
                notes.append(f"{title}: no image (not on www.eurocontrol.int: {pub.image_url})")
            elif not SLUG_RE.fullmatch(slug):
                notes.append(f"{title}: no image (URL slug {slug!r} is not a safe file name)")
            else:
                image_url = pub.image_url
        titles.append(title)
        added.append(NewItem(key, group_year(row, title, pub.published), item, image_url))
    return SeriesResult(key, added, notes=notes)


def _with_image(item: dict, image: str) -> dict:
    """The item with `image` inserted before `external`, keeping the field order."""
    out = {k: v for k, v in item.items() if k != "external"}
    out["image"] = image
    out["external"] = item["external"]
    return out


def memoized(fn):
    """`fn` with its result cached per (string) argument."""
    cache: dict = {}

    def cached(arg):
        if arg not in cache:
            cache[arg] = fn(arg)
        return cache[arg]

    return cached


def _drifted_sources(sources, listing: Listing) -> set[str]:
    """Sources whose listing has entries but none matches any series row using it.

    Known entries count as matches, and so do rows of other data files sharing the
    source, so this only fires when the site's wording no longer fits the patterns.
    An empty listing is not drift: sitemap discovery only looks at recent publications.
    """
    drifted = set()
    for source in sources:
        try:
            entries = listing(source)
        except Exception:
            continue  # reported by find_new for the series using this source
        rows = [s for s in SERIES if s.source == source]
        if entries and not any(render_title(row, e, []) is not None for e in entries for row in rows):
            drifted.add(source)
    return drifted


def run(repo_root: Path, fetch=eurocontrol.fetch, dry_run: bool = False, max_new: int = 5,
        only: set[str] | None = None, fetch_image=eurocontrol.fetch_image,
        listing: Listing | None = None) -> list[SeriesResult]:
    fetch = memoized(fetch)  # each page is fetched at most once per run
    listing = memoized(listing or make_listing(fetch))  # and each source listed at most once
    groups: dict[str, list[Series]] = {}
    for s in SERIES:
        if only is None or s.key in only:
            groups.setdefault(s.key, []).append(s)

    drifted = _drifted_sources(dict.fromkeys(s.source for rows in groups.values() for s in rows), listing)

    results: list[SeriesResult] = []
    for key, rows in groups.items():
        try:
            path = repo_root / "data" / f"{key}.yml"
            data = store.load(path)
            result = find_new(rows, data, fetch, max_new, listing)
            # Writing re-serialises the whole file; refuse if that would change existing lines.
            if result.added and not store.roundtrips(path):
                raise ValueError(f"{path.name} does not round-trip byte-identically through the "
                                 "YAML store (hand-edited layout?); left unchanged")
            if result.added and not dry_run:
                images: dict[Path, bytes] = {}
                auto_root = (repo_root / "static/images/auto").resolve()
                for new in result.added:
                    if new.image_url:
                        try:
                            slug = _slug(new.item["url"])
                            stem = (auto_root / key / slug).resolve()
                            if stem.parent != auto_root / key:
                                raise ValueError(f"image path escapes static/images/auto/{key}: {stem}")
                            # Downloaded now (the extension comes from the Content-Type) but
                            # written below, after the YAML is saved.
                            blob, ext = fetch_image(new.image_url)
                            images[stem.with_name(stem.name + ext)] = blob
                            new.image_path = f"static/images/auto/{key}/{slug}{ext}"
                            new.item = _with_image(new.item, f"/images/auto/{key}/{slug}{ext}")
                        except Exception as e:
                            result.notes.append(
                                f"{new.item['title']}: no image ({type(e).__name__}: {e})")
                    store.insert_item(data, new.year, new.item)
                store.dump(data, path)
                # Only after the YAML is saved, so a failed series leaves no orphan images.
                for dest, blob in images.items():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(blob)
        except Exception as e:
            result = SeriesResult(key, [], f"{type(e).__name__}: {e}")
        drift = [f"no listing entries matched for {src} — site wording may have changed"
                 for src in dict.fromkeys(r.source for r in rows) if src in drifted]
        if drift:
            result.error = "; ".join(filter(None, [result.error, *drift]))
        results.append(result)
    return results


def report_unmatched(listing: Listing, repo_root: Path = REPO_ROOT) -> list[eurocontrol.ListingEntry]:
    """STATFOR listing entries whose URL is in none of the pub_statfor_*.yml files."""
    known: set[str] = set()
    for name in STATFOR_FILES:
        known |= store.known_urls(store.load(repo_root / "data" / f"{name}.yml"))
    entries = listing(STATFOR_SOURCE)
    return [e for e in entries if e.url not in known]
