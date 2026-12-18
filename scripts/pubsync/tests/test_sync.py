import difflib
import shutil
from datetime import date
from pathlib import Path

import pytest

from scripts.pubsync import eurocontrol, store, sync

FIX = Path(__file__).parent / "fixtures"
ONLY = {"pub_coda_flad", "pub_eao"}
FLAD_NEW = [
    "All-causes delay to air transport in Europe for September 2026",
    "All-causes delay to air transport in Europe for August 2026",
    "All-causes delay to air transport in Europe for July 2026",
]


def _fx(name):
    return (FIX / name).read_text(encoding="utf-8")


LISTINGS = {
    eurocontrol.listing_url("product:1249"): "listing_product_1249.html",
    eurocontrol.listing_url("product:805"): "listing_product_805.html",
    eurocontrol.listing_url("product:801"): "listing_product_801.html",
}


def make_fetch(overrides=None, calls=None):
    overrides = overrides or {}

    def fetch(url):
        if calls is not None:
            calls.append(url)
        if url in overrides:
            return overrides[url]
        if url in LISTINGS:
            return _fx(LISTINGS[url])
        if "/publication/" in url:
            return _fx("pub_flad_sep_2026.html" if "all-causes" in url else "pub_eao_2026_w41.html")
        raise AssertionError(f"unexpected fetch {url}")

    return fetch


def fake_image(url):
    return b"jpg", ".jpg"


@pytest.fixture
def tmp_repo(tmp_path):
    # A frozen copy of data/pub_*.yml, so hand edits to the live files cannot break the tests.
    shutil.copytree(FIX / "data", tmp_path / "data")
    (tmp_path / "static").mkdir()
    return tmp_path


def _drop_flad_items(repo, titles):
    """Textually delete the 5-line item blocks with these titles (file stays hand-written)."""
    path = repo / "data/pub_coda_flad.yml"
    lines = path.read_text().splitlines(keepends=True)
    out, skipping = [], False
    for line in lines:
        if line.startswith("      - title: "):
            skipping = any(f'"{t}"' in line for t in titles)
        elif not line.startswith("        "):
            skipping = False
        if not skipping:
            out.append(line)
    assert len(out) == len(lines) - 5 * len(titles)
    path.write_text("".join(out))


def _flad_titles(repo):
    data = store.load(repo / "data/pub_coda_flad.yml")
    return [i["title"] for g in data["years"] for i in g["items"]]


def run(repo, **kw):
    kw.setdefault("fetch", make_fetch())
    kw.setdefault("listing", sync.library_listing(kw["fetch"]))
    kw.setdefault("only", ONLY)
    kw.setdefault("fetch_image", fake_image)
    return sync.run(repo, **kw)


def test_flad_backfills_missing_months_in_order(tmp_repo):
    _drop_flad_items(tmp_repo, FLAD_NEW)
    run(tmp_repo)
    titles = _flad_titles(tmp_repo)
    june = "All-causes delay to air transport in Europe for June 2026"
    pos = [titles.index(t) for t in FLAD_NEW + [june]]
    assert pos == sorted(pos) and len(set(pos)) == 4
    flad = store.load(tmp_repo / "data/pub_coda_flad.yml")
    added = next(i for g in flad["years"] for i in g["items"] if i["title"] == FLAD_NEW[0])
    assert "image" not in added
    assert list(added) == ["title", "date", "description", "url", "external"]
    assert not any(r.notes for r in run(tmp_repo))  # images are off for FLAD: nothing to note


def test_second_run_adds_nothing(tmp_repo):
    _drop_flad_items(tmp_repo, FLAD_NEW)
    run(tmp_repo)
    before = (tmp_repo / "data/pub_coda_flad.yml").read_text()
    results = run(tmp_repo)
    assert all(not r.added for r in results)
    assert (tmp_repo / "data/pub_coda_flad.yml").read_text() == before


def test_too_many_new_skips_series(tmp_repo):
    (tmp_repo / "data/pub_coda_flad.yml").write_text("years: []\n")
    r = next(r for r in run(tmp_repo) if r.key == "pub_coda_flad")
    assert r.added == [] and "max_new" in r.error
    assert (tmp_repo / "data/pub_coda_flad.yml").read_text() == "years: []\n"


def test_listing_failure_isolated(tmp_repo):
    broken = make_fetch({eurocontrol.listing_url("product:805"): "<html></html>"})
    results = {r.key: r for r in run(tmp_repo, fetch=broken)}
    assert results["pub_coda_flad"].error
    assert results["pub_eao"].error is None


def _eao_missing_one(repo):
    """Remove the item for the newest EAO in the fixture listing (by URL, wherever it sits)."""
    path = repo / "data/pub_eao.yml"
    newest = eurocontrol.parse_listing(_fx("listing_product_1249.html"))[0].url
    data = store.load(path)
    for g in data["years"]:
        g["items"][:] = [i for i in g["items"] if eurocontrol.normalize_url(str(i["url"])) != newest]
    store.dump(data, path)
    return newest


def _eao_items(repo):
    return [i for g in store.load(repo / "data/pub_eao.yml")["years"] for i in g["items"]]


def test_eao_adds_item_with_image(tmp_repo):
    newest = _eao_missing_one(tmp_repo)
    results = run(tmp_repo)
    r = next(r for r in results if r.key == "pub_eao")
    assert len(r.added) == 1
    item = r.added[0].item
    assert item["url"] == newest
    assert item["image"].startswith("/images/auto/pub_eao/")
    assert (tmp_repo / "static" / item["image"].lstrip("/")).read_bytes() == b"jpg"


def test_image_download_failure_adds_item_without_image(tmp_repo):
    _eao_missing_one(tmp_repo)

    def boom(url):
        raise OSError("down")

    r = next(r for r in run(tmp_repo, fetch_image=boom) if r.key == "pub_eao")
    assert len(r.added) == 1 and "image" not in r.added[0].item
    assert r.notes == [f"{r.added[0].item['title']}: no image (OSError: down)"]
    added = next(i for i in _eao_items(tmp_repo) if i["url"] == r.added[0].item["url"])
    assert "image" not in added


def test_missing_og_tags_still_adds(tmp_repo):
    _eao_missing_one(tmp_repo)
    bare = make_fetch()

    def fetch(url):
        html = bare(url)
        return "\n".join(l for l in html.splitlines() if "og:" not in l) if "/publication/" in url else html

    r = next(r for r in run(tmp_repo, fetch=fetch) if r.key == "pub_eao")
    assert len(r.added) == 1
    item = r.added[0].item
    assert item["description"] == "Biweekly overview of European aviation activity."
    assert "image" not in item
    assert r.notes == [f"{item['title']}: no image (page has no og:image)"]


def test_dry_run_writes_nothing(tmp_repo):
    _drop_flad_items(tmp_repo, FLAD_NEW)
    before = {p: p.read_bytes() for p in (tmp_repo / "data").glob("*.yml")}
    results = run(tmp_repo, dry_run=True)
    assert [n.item["title"] for n in next(r for r in results if r.key == "pub_coda_flad").added] == FLAD_NEW[::-1]
    assert {p: p.read_bytes() for p in (tmp_repo / "data").glob("*.yml")} == before
    assert not list((tmp_repo / "static").rglob("*"))


def test_each_listing_fetched_once(tmp_repo):
    calls = []
    run(tmp_repo, fetch=make_fetch(calls=calls), only={"pub_coda_flad", "pub_coda_digest"})
    listing = eurocontrol.listing_url("product:805")
    assert calls.count(listing) == 1


def test_unmatched_statfor_reported(tmp_repo):
    unmatched = sync.report_unmatched(sync.library_listing(make_fetch()), tmp_repo)
    assert "https://www.eurocontrol.int/publication/eurocontrol-forecast-update-2026-2032" in {
        e.url for e in unmatched}


def _assert_only_additions(before: str, after: str):
    diff = list(difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm="", n=0))
    body = [l for l in diff if not l.startswith(("---", "+++", "@@"))]
    assert body and all(l.startswith("+") for l in body), "\n".join(diff)


def test_flad_insert_only_adds_lines(tmp_repo):
    path = tmp_repo / "data/pub_coda_flad.yml"
    _drop_flad_items(tmp_repo, FLAD_NEW)
    before = path.read_text()
    run(tmp_repo)
    _assert_only_additions(before, path.read_text())


def test_flash_insert_only_adds_lines(tmp_repo):
    path = tmp_repo / "data/pub_flash.yml"
    before = path.read_text()
    url = "/publication/eurocontrol-flash-briefing-2026-week-99"
    listing = f'<html><a href="{url}">EUROCONTROL Flash Briefing 2026 - Week 99</a></html>'
    fetch = make_fetch({eurocontrol.listing_url("product:1245"): listing})
    results = run(tmp_repo, fetch=fetch, only={"pub_flash"})
    assert len(results[0].added) == 1
    after = path.read_text()
    _assert_only_additions(before, after)
    assert "Flash Briefing 2026 - Week 99" in after


def test_images_not_written_when_series_fails_after_download(tmp_repo, monkeypatch):
    _eao_missing_one(tmp_repo)

    def failing_dump(data, path):
        raise OSError("disk full")

    monkeypatch.setattr(store, "dump", failing_dump)
    r = next(r for r in run(tmp_repo) if r.key == "pub_eao")
    assert r.error and not r.added
    assert not list((tmp_repo / "static").rglob("*.jpg"))


def _flash_repo_run(tmp_repo, href, page_edit=None, fetch_image=fake_image):
    listing = f'<html><a href="{href}">EUROCONTROL Flash Briefing 2026 - Week 99</a></html>'
    base = make_fetch({eurocontrol.listing_url("product:1245"): listing})

    def fetch(url):
        html = base(url)
        return page_edit(html) if page_edit and "/publication/" in url else html

    return run(tmp_repo, fetch=fetch, only={"pub_flash"}, fetch_image=fetch_image)[0]


def test_scraped_description_is_html_escaped(tmp_repo):
    def edit(html):
        import re
        return re.sub(r'(<meta property="og:description" content=")[^"]*"',
                      r'\1&lt;script&gt;alert(1)&lt;/script&gt; R&amp;D"', html)

    r = _flash_repo_run(tmp_repo, "/publication/flash-99", edit)
    assert r.added[0].item["description"] == "&lt;script&gt;alert(1)&lt;/script&gt; R&amp;D"
    stored = (tmp_repo / "data/pub_flash.yml").read_text()
    assert "&lt;script&gt;alert(1)&lt;/script&gt; R&amp;D" in stored


def test_off_site_image_url_is_skipped(tmp_repo):
    called = []
    edit = lambda h: h.replace("https://www.eurocontrol.int/sites", "https://evil.example/sites")  # noqa: E731
    r = _flash_repo_run(tmp_repo, "/publication/flash-99", edit,
                        fetch_image=lambda u: called.append(u) or (b"x", ".jpg"))
    assert len(r.added) == 1 and "image" not in r.added[0].item and not called
    assert "no image (not on www.eurocontrol.int: https://evil.example/" in r.notes[0]


@pytest.mark.parametrize("slug", ["..", "Foo%2F..", "UPPER", ".hidden", "a" * 200])
def test_unsafe_slug_skips_image(tmp_repo, slug):
    called = []
    r = _flash_repo_run(tmp_repo, f"/publication/{slug}",
                        fetch_image=lambda u: called.append(u) or (b"x", ".jpg"))
    assert r.error is None and len(r.added) == 1
    assert "image" not in r.added[0].item and not called
    assert not list((tmp_repo / "static").rglob("*.jpg"))
    assert "is not a safe file name" in r.notes[0]


@pytest.mark.parametrize("evil", ["../../evil", "..", "../pub_eao/x"])
def test_destination_outside_static_auto_is_refused(tmp_repo, monkeypatch, evil):
    monkeypatch.setattr(sync, "SLUG_RE", __import__("re").compile(r".+"))  # bypass the slug filter
    monkeypatch.setattr(sync, "_slug", lambda url: evil)
    called = []
    r = _flash_repo_run(tmp_repo, "/publication/flash-99",
                        fetch_image=lambda u: called.append(u) or (b"x", ".jpg"))
    assert len(r.added) == 1 and "image" not in r.added[0].item
    assert not called and not list(tmp_repo.rglob("*.jpg"))
    assert "image path escapes static/images/auto/pub_flash" in r.notes[0]


def test_file_that_does_not_roundtrip_is_left_alone(tmp_repo):
    _drop_flad_items(tmp_repo, FLAD_NEW)
    path = tmp_repo / "data/pub_coda_flad.yml"
    path.write_text(path.read_text().replace("title: ", "title:   ", 1))
    before = path.read_bytes()
    results = {r.key: r for r in run(tmp_repo)}
    assert results["pub_coda_flad"].added == []
    assert "round-trip" in results["pub_coda_flad"].error
    assert path.read_bytes() == before
    assert results["pub_eao"].error is None  # other series unaffected


def _listing(*titles):
    return "<html>" + "".join(f'<a href="/publication/p{i}">{t}</a>' for i, t in enumerate(titles)) + "</html>"


def test_source_with_no_matching_entries_is_an_error(tmp_repo):
    fetch = make_fetch({eurocontrol.listing_url("product:1245"): _listing("Flash news, reworded")})
    r = run(tmp_repo, fetch=fetch, only={"pub_flash"})[0]
    assert r.added == []
    assert r.error == ("no listing entries matched for product:1245 — site wording may have changed")


def test_known_entries_count_as_matches(tmp_repo):
    # All fixture EAO entries are already in the data file: nothing new, but no drift either.
    r = run(tmp_repo, only={"pub_eao"})[0]
    assert r.added == [] and r.error is None


def test_shared_source_counts_matches_of_other_series(tmp_repo):
    # Only digest titles on the shared product:805 page: FLAD itself matches nothing, but the
    # source still matches a series row, so it is not drift.
    listing = _listing("All-causes delays to air transport in Europe - Annual 2025")
    fetch = make_fetch({eurocontrol.listing_url("product:805"): listing})
    r = run(tmp_repo, fetch=fetch, only={"pub_coda_flad"})[0]
    assert r.error is None


@pytest.mark.parametrize("ext", [".jpg", ".png", ".webp", ".gif"])
def test_image_extension_follows_content_type(tmp_repo, ext):
    r = _flash_repo_run(tmp_repo, "/publication/flash-99", fetch_image=lambda u: (b"img", ext))
    new = r.added[0]
    assert new.item["image"] == f"/images/auto/pub_flash/flash-99{ext}"
    assert new.image_path == f"static/images/auto/pub_flash/flash-99{ext}"
    assert list(new.item) == ["title", "date", "description", "url", "image", "external"]
    assert (tmp_repo / new.image_path).read_bytes() == b"img"
    assert [p.name for p in (tmp_repo / "static").rglob("*.*")] == [f"flash-99{ext}"]
    stored = next(i for g in store.load(tmp_repo / "data/pub_flash.yml")["years"] for i in g["items"]
                  if i["url"] == new.item["url"])
    assert stored["image"] == new.item["image"]
    assert r.notes == []


# Discovery through sitemap.xml (the default since /library is behind a Cloudflare challenge).

TODAY = date(2026, 10, 28)
EAO_W41 = "https://www.eurocontrol.int/publication/eurocontrol-european-aviation-overview-2026-week-41"
FLAD_SEP = "https://www.eurocontrol.int/publication/all-causes-delay-air-transport-europe-september-2026"
OLD_EDIT = "https://www.eurocontrol.int/publication/all-causes-delay-air-transport-europe-january-2019"


def _urlset(*rows):
    urls = "".join(f"<url><loc>{u}</loc>" + (f"<lastmod>{m}</lastmod>" if m else "") + "</url>"
                   for u, m in rows)
    return f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>'


SITEMAP = {
    eurocontrol.SITEMAP_URL: '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                             f"<sitemap><loc>{eurocontrol.SITEMAP_URL}?page=1</loc></sitemap>"
                             f"<sitemap><loc>{eurocontrol.SITEMAP_URL}?page=2</loc></sitemap></sitemapindex>",
    f"{eurocontrol.SITEMAP_URL}?page=1": _urlset(
        (EAO_W41, "2026-10-15T10:00:00+02:00"),
        (FLAD_SEP, "2026-10-26T09:00:00+01:00"),
        ("https://www.eurocontrol.int/publication/too-old", "2026-01-02T09:00:00+01:00"),
        ("https://www.eurocontrol.int/news/recent", "2026-10-27T09:00:00+01:00"),
        ("https://www.eurocontrol.int/publication/no-lastmod", None),
    ),
    # Re-edited recently, but published long ago (the FLAD fixture page stands in, re-dated below).
    f"{eurocontrol.SITEMAP_URL}?page=2": _urlset((OLD_EDIT, "2026-10-20T09:00:00+02:00")),
}


def site_fetch(calls=None, overrides=None):
    pages = {**SITEMAP, **(overrides or {})}

    def fetch(url):
        if calls is not None:
            calls.append(url)
        if url in pages:
            return pages[url]
        if url == OLD_EDIT:
            return _fx("pub_flad_sep_2026.html").replace("2026-10-26T", "2019-02-26T")
        if url in (EAO_W41, FLAD_SEP):
            return _fx("pub_eao_2026_w41.html" if url == EAO_W41 else "pub_flad_sep_2026.html")
        raise AssertionError(f"unexpected fetch {url}")

    return fetch


def test_sitemap_listing_groups_recent_publications_by_product():
    calls = []
    listing = sync.sitemap_listing(site_fetch(calls), today=TODAY)
    assert listing("product:1249") == [eurocontrol.ListingEntry(
        EAO_W41, "EUROCONTROL European Aviation Overview 2026 - Week 41")]
    assert [e.url for e in listing("product:805")] == [FLAD_SEP]  # not the 2019 page edited lately
    assert listing("product:1245") == []
    assert listing("keywords:european aviation OVERVIEW")[0].url == EAO_W41
    # Only recently modified publication pages are fetched, and the whole site only once.
    assert sorted(set(calls)) == sorted(calls)
    assert not any(u.endswith(("/too-old", "/recent", "/no-lastmod")) for u in calls)


def test_sitemap_listing_newest_first():
    listing = sync.sitemap_listing(site_fetch(), today=TODAY)
    both = [e.url for s in ("product:805", "product:1249") for e in listing(s)]
    assert both == [FLAD_SEP, EAO_W41]
    # Same product: still newest first.
    fetch = site_fetch()
    listing = sync.sitemap_listing(lambda u: fetch(u).replace("product%3A1249", "product%3A805"),
                                   today=TODAY)
    assert [e.url for e in listing("product:805")] == [FLAD_SEP, EAO_W41]


def test_sitemap_without_recent_publications_is_an_error():
    with pytest.raises(eurocontrol.ListingParseError, match="no publications"):
        sync.sitemap_listing(site_fetch(), today=date(2027, 6, 1))


def test_run_discovers_through_sitemap_by_default(tmp_repo, monkeypatch):
    monkeypatch.setattr(sync, "date", type("D", (), {"today": staticmethod(lambda: TODAY)}))
    _eao_missing_one(tmp_repo)
    results = {r.key: r for r in sync.run(tmp_repo, fetch=site_fetch(), only=ONLY, fetch_image=fake_image)}
    assert [n.item["url"] for n in results["pub_eao"].added] == [EAO_W41]
    assert results["pub_eao"].error is None and results["pub_coda_flad"].error is None


def test_discovery_failure_is_reported_for_every_series(tmp_repo):
    def blocked(url):
        raise eurocontrol.ChallengeError(f"blocked by a Cloudflare bot challenge: {url}")

    results = sync.run(tmp_repo, fetch=blocked, only=ONLY, fetch_image=fake_image)
    assert {r.key for r in results} == ONLY
    assert all("Cloudflare" in r.error and not r.added for r in results)


def test_empty_listing_is_not_drift(tmp_repo):
    # A yearly series often has nothing in the recent window; that is not changed wording.
    r = run(tmp_repo, listing=lambda source: [], only={"pub_ace"})[0]
    assert r.added == [] and r.error is None
