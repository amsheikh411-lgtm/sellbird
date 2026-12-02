"""Regression tests for signal accuracy: every fact carries how it was
established, and missing information never becomes a positive claim.

Each test pins one root cause found while auditing real local-trade sites:
whole-sitemap freshness read as blog freshness, a software vendor read as an
agency, a robots.txt parser that ignored `User-agent: *`, and OpenStreetMap's
missing website tag read as "has no website".
"""

import os
import tempfile
from datetime import date, timedelta

import httpx
import pytest
import pytest_asyncio

from harvey.collectors import discover as D
from harvey.collectors.profile import ProfileCollector, robots_full_block
from harvey.models.company import Company
from harvey.signals import SIGNAL_CATALOG, seed_signal_catalog
from harvey.state import StateManager

ALL = {s["code"] for s in SIGNAL_CATALOG}


@pytest_asyncio.fixture
async def state():
    with tempfile.TemporaryDirectory() as tmp:
        sm = StateManager(os.path.join(tmp, "t.db"))
        await sm.init_db()
        yield sm


def collector(pages: dict[str, tuple[int, str]]):
    """A ProfileCollector whose HTTP layer serves ``pages`` (url -> (status, body))."""
    c = ProfileCollector.__new__(ProfileCollector)
    c.confirmed = ALL

    async def fake_get_status(url):
        return pages.get(url, (404, ""))

    async def fake_get(url):
        return (await fake_get_status(url))[1]

    c._get_status = fake_get_status
    c._get = fake_get
    return c


HOME = "<html><head></head><body><h1>Acme Roofing</h1></body></html>"


def by_code(obs):
    return {o["signal_code"]: o for o in obs}


def iso(days_ago: int) -> str:
    return (date.today() - timedelta(days=days_ago)).isoformat()


# ── every observation is classified and evidenced ──

@pytest.mark.asyncio
async def test_every_profile_observation_is_classified():
    c = collector({"https://acme.com": (200, HOME)})
    obs = await c.profile_company("c1", "acme.com")
    assert obs
    for o in obs:
        assert o["verification"] in ("VERIFIED", "UNCERTAIN", "UNAVAILABLE"), o
        assert o["evidence"], f"{o['signal_code']} has no evidence"
        assert o["evidence_url"], f"{o['signal_code']} has no source URL"


@pytest.mark.asyncio
async def test_absent_ad_tag_is_uncertain_not_a_confident_no():
    c = collector({"https://acme.com": (200, HOME)})
    rows = by_code(await c.profile_company("c1", "acme.com"))
    assert rows["RUNNING_GOOGLE_ADS"]["value_num"] == 0
    assert rows["RUNNING_GOOGLE_ADS"]["verification"] == "UNCERTAIN"


@pytest.mark.asyncio
async def test_present_ad_tag_is_verified_with_the_snippet():
    home = HOME.replace("</head>",
                        '<script src="https://www.googletagmanager.com/gtag/js?id=AW-123"></script></head>')
    c = collector({"https://acme.com": (200, home)})
    rows = by_code(await c.profile_company("c1", "acme.com"))
    g = rows["RUNNING_GOOGLE_ADS"]
    assert g["value_num"] == 1 and g["verification"] == "VERIFIED"
    assert "AW-123" in g["evidence"]


# ── blog freshness comes from blog posts, not the whole sitemap ──

def sitemap_index(*children):
    locs = "".join(f"<sitemap><loc>{u}</loc><lastmod>{d}</lastmod></sitemap>"
                   for u, d in children)
    return f'<?xml version="1.0"?><sitemapindex>{locs}</sitemapindex>'


def urlset(*urls):
    locs = "".join(f"<url><loc>{u}</loc><lastmod>{d}</lastmod></url>" for u, d in urls)
    return f'<?xml version="1.0"?><urlset>{locs}</urlset>'


@pytest.mark.asyncio
async def test_recent_page_edit_does_not_hide_an_abandoned_blog():
    """A page edited this year must not hide a blog whose last post is 15 months old."""
    c = collector({
        "https://acme.com": (200, HOME),
        "https://acme.com/sitemap.xml": (200, sitemap_index(
            ("https://acme.com/post-sitemap.xml", iso(470)),
            ("https://acme.com/page-sitemap.xml", iso(5)))),
        "https://acme.com/post-sitemap.xml": (200, urlset(
            ("https://acme.com/roof-tips/", iso(470)))),
        "https://acme.com/page-sitemap.xml": (200, urlset(
            ("https://acme.com/", iso(5)), ("https://acme.com/contact/", iso(5)))),
    })
    stale = by_code(await c.profile_company("c1", "acme.com"))["BLOG_STALE"]
    assert stale["value_num"] == 1 and stale["verification"] == "VERIFIED"
    assert iso(470) in stale["value_text"]


@pytest.mark.asyncio
async def test_active_blog_is_not_stale():
    """A blog that posted yesterday."""
    c = collector({
        "https://acme.com": (200, HOME),
        "https://acme.com/sitemap.xml": (200, sitemap_index(
            ("https://acme.com/post-sitemap.xml", iso(1)))),
        "https://acme.com/post-sitemap.xml": (200, urlset(
            ("https://acme.com/storm-season/", iso(1)))),
    })
    stale = by_code(await c.profile_company("c1", "acme.com"))["BLOG_STALE"]
    assert stale["value_num"] == 0, "a blog posted yesterday must not count as stale"


@pytest.mark.asyncio
async def test_site_without_a_blog_is_unavailable_not_stale():
    """A three-page site with no blog at all."""
    c = collector({
        "https://acme.com": (200, HOME),
        "https://acme.com/sitemap.xml": (200, urlset(
            ("https://acme.com/", iso(1500)), ("https://acme.com/contact_us", iso(1500)))),
    })
    stale = by_code(await c.profile_company("c1", "acme.com"))["BLOG_STALE"]
    assert stale["verification"] == "UNAVAILABLE" and stale["value_num"] is None


@pytest.mark.asyncio
async def test_unavailable_rows_never_join_a_cohort(state):
    await seed_signal_catalog(state)
    cid = await state.add_company(Company(name="Acme", domain="acme.com"))
    await state.add_observations([{
        "company_id": cid, "signal_code": "BLOG_STALE", "collector": "profile",
        "value_num": None, "verification": "UNAVAILABLE", "evidence": "no blog",
    }])
    assert await state.cohort(["BLOG_STALE"]) == []
    stored = (await state.get_observations(company_id=cid))[0]
    assert stored["verification"] == "UNAVAILABLE" and stored["evidence"] == "no blog"


# ── a software platform is not an agency ──

def test_platform_vendor_credit_is_not_an_agency():
    """A footer reading 'Developed by Buildertrend'."""
    html = ('<footer>Acme Roofing &copy; 2026 Developed by '
            '<a href="http://buildertrendwebsites.com">Buildertrend</a></footer>')
    c = collector({})
    assert c.detect_agency(html, "acmeroofing.com") is None
    platform = c.detect_platform(html)
    assert platform and "Buildertrend" in platform[0] and "Developed by" in platform[2]


@pytest.mark.asyncio
async def test_platform_lands_in_tech_stack():
    html = HOME.replace("</body>", '<footer>Developed by <a href="http://buildertrendwebsites.com">'
                                   'Buildertrend</a></footer></body>')
    rows = by_code(await collector({"https://acme.com": (200, html)})
                   .profile_company("c1", "acme.com"))
    assert "INCUMBENT_AGENCY" not in rows
    assert "Buildertrend" in rows["TECH_STACK"]["value_text"]


# ── robots.txt is read the way crawlers read it ──

@pytest.mark.parametrize("robots, agent, blocked", [
    ("User-agent: *\nDisallow: /", "googlebot", True),
    ("User-agent: *\nDisallow: /", "gptbot", True),
    ("User-agent: *\nDisallow: /wp-admin/", "gptbot", False),   # old regex said blocked
    ("User-agent: GPTBot\nDisallow: /\n\nUser-agent: *\nDisallow:", "gptbot", True),
    ("User-agent: GPTBot\nDisallow: /\n\nUser-agent: *\nDisallow:", "googlebot", False),
    ("User-agent: Googlebot\nAllow: /\n\nUser-agent: *\nDisallow: /", "googlebot", False),
    ("", "googlebot", False),
    # CDN-managed rules prepended to the site's own file: the two `*` groups
    # merge, Allow: / ties Disallow: / and wins — the site is crawlable.
    ("User-agent: *\nContent-Signal: search=yes,ai-train=no\nAllow: /\n\n"
     "User-agent: GPTBot\nDisallow: /\n\nUser-agent: *\nDisallow: /", "googlebot", False),
    ("User-agent: *\nAllow: /\n\nUser-agent: GPTBot\nDisallow: /\n\n"
     "User-agent: *\nDisallow: /", "gptbot", True),
])
def test_robots_full_block(robots, agent, blocked):
    assert robots_full_block(robots, agent)[0] is blocked


@pytest.mark.asyncio
async def test_unfetchable_robots_is_unavailable():
    c = collector({"https://acme.com": (200, HOME), "https://acme.com/robots.txt": (503, "")})
    rows = by_code(await c.profile_company("c1", "acme.com"))
    assert rows["SEARCH_ENGINES_BLOCKED"]["verification"] == "UNAVAILABLE"
    assert rows["BLOCKS_AI_CRAWLERS"]["value_num"] is None


@pytest.mark.asyncio
async def test_blocked_search_engines_are_verified_with_the_rule():
    c = collector({"https://acme.com": (200, HOME),
                   "https://acme.com/robots.txt": (200, "User-agent: *\nDisallow: /\n")})
    rows = by_code(await c.profile_company("c1", "acme.com"))
    se = rows["SEARCH_ENGINES_BLOCKED"]
    assert se["value_num"] == 1 and se["verification"] == "VERIFIED"
    assert "Disallow: /" in se["evidence"]


# ── OpenStreetMap's missing tag is not "no website" ──

def test_osm_missing_website_tag_is_not_a_no_website_claim():
    biz = D.Business(name="Acme", provider="osm", has_website=False,
                     external_id="osm:node/1",
                     source_url="https://www.openstreetmap.org/node/1")
    rows = {r["signal_code"]: r for r in D._observations(biz, "c1", ALL, "run")}
    assert rows["NO_WEBSITE"]["verification"] == "UNAVAILABLE"
    assert rows["NO_WEBSITE"]["value_num"] is None


# ── Overpass resilience ──

def _client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_overpass_502_moves_on_to_the_next_mirror(monkeypatch):
    """overpass-api.de answers 502 under load; that used to be fatal."""
    monkeypatch.setattr(D.OpenStreetMap, "BACKOFF", 0.0)
    hosts = []

    def handler(request):
        hosts.append(request.url.host)
        if request.url.host == "overpass-api.de":
            return httpx.Response(502, text="Bad Gateway")
        return httpx.Response(200, json={"elements": [{
            "type": "node", "id": 7, "tags": {"name": "Acme Roofing", "craft": "roofer"}}]})

    async with _client(handler) as client:
        out = await D.OpenStreetMap().fetch(client, {}, D.DiscoveryQuery(
            term="roofing", coordinate="29.76,-95.37,40"))
    assert [b.name for b in out] == ["Acme Roofing"]
    assert hosts[:2] == ["overpass-api.de", "overpass.kumi.systems"]


@pytest.mark.asyncio
async def test_overpass_retries_rounds_with_backoff(monkeypatch):
    monkeypatch.setattr(D.OpenStreetMap, "BACKOFF", 0.0)
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] <= len(D.OpenStreetMap.ENDPOINTS):  # whole first round fails
            return httpx.Response(504, text="")
        return httpx.Response(200, json={"elements": []})

    async with _client(handler) as client:
        out = await D.OpenStreetMap().fetch(client, {}, D.DiscoveryQuery(
            term="roofing", coordinate="29.76,-95.37,40"))
    assert out == [] and calls["n"] == len(D.OpenStreetMap.ENDPOINTS) + 1


@pytest.mark.asyncio
async def test_overpass_answers_are_cached(monkeypatch, tmp_path):
    monkeypatch.setattr(D.OpenStreetMap, "CACHE_TTL_HOURS", 72)
    monkeypatch.setattr(D.OpenStreetMap, "_cache_path",
                        classmethod(lambda cls, body: tmp_path / "c.json"))
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return httpx.Response(200, json={"elements": [{
            "type": "node", "id": 9, "tags": {"name": "Cached Co", "craft": "roofer"}}]})

    q = D.DiscoveryQuery(term="roofing", coordinate="29.76,-95.37,40")
    async with _client(handler) as client:
        first = await D.OpenStreetMap().fetch(client, {}, q)
        second = await D.OpenStreetMap().fetch(client, {}, q)
    assert [b.name for b in first] == [b.name for b in second] == ["Cached Co"]
    assert calls["n"] == 1, "the second identical query must come from the cache"


# ── targeting strategy stays separate from provider search terms ──

def test_discovery_terms_do_not_replace_the_icp():
    from types import SimpleNamespace
    icp = SimpleNamespace(industries=["Veterinary clinics", "Roofing contractors"],
                          geography=["Denver, CO"], geo_coordinates={},
                          discovery_terms={"osm": ["roofing", "plumbing"]})
    config = SimpleNamespace(icp=icp, product=SimpleNamespace(name="Sites"))
    assert [q.term for q in D.build_queries(config, provider="osm")] == ["roofing", "plumbing"]
    assert [q.term for q in D.build_queries(config, provider="serper")] == icp.industries
    assert [q.term for q in D.build_queries(config, provider="osm", terms=["hvac"])] == ["hvac"]


# ── a page that isn't the business's is not evidence about the business ──

@pytest.mark.asyncio
async def test_foreign_page_downgrades_every_signal():
    """A lapsed listing domain that now serves a spam page with a Meta pixel."""
    spam = ('<html><head><title>Online Slots Jackpot</title>'
            '<script src="https://connect.facebook.net/en_US/fbevents.js"></script>'
            '</head><body>slot gacor</body></html>')
    c = collector({"https://acmehvac.com": (200, spam)})
    obs = await c.profile_company("c1", "acmehvac.com", name="Acme HVAC")
    assert obs
    assert all(o["verification"] == "UNCERTAIN" and o["confidence"] <= 0.3 for o in obs)
    assert "SITE IDENTITY UNCONFIRMED" in by_code(obs)["RUNNING_META_ADS"]["evidence"]


@pytest.mark.asyncio
async def test_own_page_keeps_its_verification():
    c = collector({"https://acme.com": (200, HOME)})
    rows = by_code(await c.profile_company("c1", "acme.com", name="Acme Roofing LLC"))
    assert rows["NO_SCHEMA_MARKUP"]["verification"] == "VERIFIED"
