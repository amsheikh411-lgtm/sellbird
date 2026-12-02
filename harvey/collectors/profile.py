"""PROFILE collector — what a business is, from three HTTP requests.

Cost: $0. No browser, no model. Homepage + robots.txt + sitemap.xml (+ the
team and careers pages when present), then regex over HTML we already hold.

This is the highest value-per-effort stage in the pipeline: it produces the
signals that actually make an email specific — who their incumbent agency is,
whether they're spending on ads today, what's missing from their site.
"""

import asyncio
import logging
from html import unescape as html_unescape
import random
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse

import httpx

logger = logging.getLogger("harvey.collectors.profile")

TIMEOUT = httpx.Timeout(connect=8.0, read=12.0, write=8.0, pool=8.0)
USER_AGENTS = [
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
]

# ── Agency detection ──────────────────────────────────────────────────
# Links that appear in footers but are never the site's agency. Matched as
# substrings against the link host.
BENIGN_HOSTS = (
    # social
    "facebook.", "instagram.", "twitter.", "x.com", "linkedin.", "youtube.",
    "tiktok.", "pinterest.", "yelp.", "nextdoor.", "threads.",
    # maps / profiles
    "google.com/maps", "g.page", "maps.app.goo.gl", "goo.gl", "wa.me",
    "bing.com/maps", "apple.com/maps",
    # financing / payments / reviews
    "greensky", "wellsfargo", "synchrony", "affirm", "klarna", "paypal",
    "stripe.com", "bbb.org", "angi.com", "homeadvisor", "houzz.",
    "trustpilot", "birdeye", "podium.com",
    # accessibility / compliance widgets
    "accessibe", "userway", "audioeye", "termly", "iubenda", "onetrust",
    # infra / CDNs / platforms
    "cloudflare", "godaddy", "wordpress.org", "wix.com", "squarespace.com",
    "shopify.com", "webflow.com", "duda.co", "gtranslate", "jquery",
    "gstatic", "googleapis", "cloudfront", "akamai", "w3.org", "schema.org",
    # industry bodies / certs
    "gaf.com", "owenscorning", "certainteed", "nrca.net", "iko.com",
    "energystar.gov", "osha.gov", "nahb.org",
)

# Credit wording → confidence. Only >= 0.75 is recorded: a wrong incumbent in
# an email is worse than saying nothing at all.
STRONG_CREDIT = re.compile(
    r"\b(powered|website|site|web\s*design|designed|developed|built|created|"
    r"marketing)\s+(by|&)\b", re.I)
DESCRIPTIVE_CREDIT = re.compile(
    r"\b(web\s*design|website\s*design|digital\s*marketing|seo|marketing\s*"
    r"agency|web\s*development)\b", re.I)
RECORD_FLOOR = 0.75

# ── Tech / platform fingerprints (name -> regexes over raw HTML) ──
TECH_FINGERPRINTS: dict[str, tuple[str, ...]] = {
    "WordPress": (r"wp-content/", r"wp-includes/"),
    "Shopify": (r"cdn\.shopify\.com", r"myshopify\.com"),
    "Wix": (r"static\.parastorage\.com",),
    "Squarespace": (r"static1\.squarespace\.com",),
    "Webflow": (r"assets\.website-files\.com", r"data-wf-domain"),
    "Duda": (r"irp\.cdn-website\.com", r"d1\.awsstatic"),
    "GoDaddy Website Builder": (r"img1\.wsimg\.com",),
    "HubSpot": (r"js\.hs-scripts\.com", r"js\.hsforms\.net"),
    "Google Analytics": (r"googletagmanager\.com/gtag", r"google-analytics\.com"),
    "Google Tag Manager": (r"googletagmanager\.com/gtm\.js",),
    "Intercom": (r"widget\.intercom\.io",),
    "Drift": (r"js\.driftt\.com",),
    "Podium": (r"connect\.podium\.com",),
    "Birdeye": (r"birdeye\.com",),
    "Calendly": (r"assets\.calendly\.com",),
    "ServiceTitan": (r"servicetitan",),
    "Jobber": (r"getjobber\.com",),
    "Housecall Pro": (r"housecallpro",),
    "CallRail": (r"cdn\.callrail\.com",),
    "Stripe": (r"js\.stripe\.com",),
}

GOOGLE_ADS = (r"googleadservices\.com", r"gtag/js\?id=AW-", r"google_conversion",
              r"googletagmanager\.com/gtag/js\?id=AW-")
META_PIXEL = (r"connect\.facebook\.net/[^\"']*fbevents\.js", r"fbq\s*\(\s*['\"]init")

BOOKING_HINTS = (r"calendly\.com", r"acuityscheduling", r"schedulicity",
                 r"squareup\.com/appointments", r"setmore", r"book(ing)?[-_]?now",
                 r"schedule[-_]?(an?[-_])?(appointment|estimate|consultation)",
                 r"housecallpro", r"getjobber\.com", r"servicetitan")

AI_CRAWLERS = ("gptbot", "google-extended", "ccbot", "anthropic-ai", "claudebot",
               "perplexitybot", "bytespider")
SEARCH_CRAWLERS = ("googlebot", "bingbot")

# Software vendors whose bundled website product puts a "Developed by X"
# credit in the footer. They build the site, but they are a platform the
# business subscribes to, not an agency you displace — calling one an
# "incumbent agency" in an email is exactly the wrong incumbent.
PLATFORM_VENDORS = {
    "buildertrend": "Buildertrend Websites (construction-software vendor)",
    "housecallpro": "Housecall Pro (field-service software)",
    "getjobber": "Jobber (field-service software)",
    "servicetitan": "ServiceTitan (field-service software)",
    "contractorsites": "ContractorSites (website platform)",
}

# A blog that hasn't published in this long counts as abandoned.
BLOG_STALE_DAYS = 180
BLOG_URL_HINT = re.compile(r"/(blog|news|articles?|posts?|insights|resources)/", re.I)


def robots_full_block(robots_txt: str, agent: str) -> tuple[bool, str]:
    """Is ``agent`` blocked from the WHOLE site? Returns (blocked, evidence).

    Follows how crawlers actually read robots.txt: rules belong to the group
    of User-agent lines above them, a crawler obeys the most specific group
    naming it and only falls back to ``*`` when none does, and only
    ``Disallow: /`` (exactly) blocks the whole site — ``Disallow: /wp-admin/``
    does not. An ``Allow:`` in the same group means the block is partial.
    """
    groups: list[tuple[list[str], list[tuple[str, str]]]] = []
    agents: list[str] = []
    rules: list[tuple[str, str]] = []
    for raw in robots_txt.splitlines():
        line = raw.split("#", 1)[0].strip()
        if ":" not in line:
            continue
        key, value = (p.strip() for p in line.split(":", 1))
        key = key.lower()
        if key == "user-agent":
            if rules:  # a User-agent after rules starts a new group
                groups.append((agents, rules))
                agents, rules = [], []
            agents.append(value.lower())
        elif key in ("allow", "disallow") and agents:
            rules.append((key, value))
    if agents:
        groups.append((agents, rules))

    agent = agent.lower()
    chosen = [g for g in groups if any(a != "*" and a in agent for a in g[0])]
    if not chosen:
        chosen = [g for g in groups if "*" in g[0]]
    # Groups naming the same agent are MERGED (RFC 9309) — a file can say
    # `User-agent: * / Allow: /` near the top and `User-agent: * /
    # Disallow: /` at the bottom (CDN-managed robots.txt prepended to the
    # site's own), and on a tie Allow wins. Judging each group alone calls
    # that site blocked when crawlers treat it as open.
    names = sorted({n for g in chosen for n in g[0]})
    merged = [rule for g in chosen for rule in g[1]]
    full = any(k == "disallow" and v == "/" for k, v in merged)
    any_allow = any(k == "allow" and v for k, v in merged)
    if full and not any_allow:
        return True, f"User-agent: {', '.join(names)} / Disallow: /"
    return False, ""

TEAM_PATHS = ("/team", "/about", "/about-us", "/our-team", "/staff",
              "/leadership", "/meet-the-team", "/company/team")
CAREERS_PATHS = ("/careers", "/jobs", "/join-us", "/employment", "/hiring",
                 "/about/careers", "/careers/")
CONTACT_PATHS = ("/contact", "/contact-us", "/get-a-quote", "/free-estimate",
                 "/request-estimate", "/quote")

# Words that are never part of a person's name. Without this, headings like
# "Request Service", "Baker History" and "Commercial Services" pass a
# Firstname-Lastname regex and become contacts — the single most common
# failure mode when scraping team pages.
NON_NAME_WORDS = frozenset("""
service services repair repairs roofing roof roofs contractor contracting
commercial residential industrial storm damage restoration installation
history about contact quote quotes estimate estimates free request get call
learn more read view our their your team staff careers jobs home page site
company companies inc llc ltd corp group solutions systems partners
gallery projects reviews testimonials financing warranty insurance claims
maintenance inspection replacement gutters siding windows doors metal shingle
shingles tile flat emergency 24 hour hours today now new best top quality
privacy policy terms conditions sitemap blog news events why choose us
areas served locations location city county state north south east west
español espanol menu skip navigation search close open toggle
""".split())

DECISION_MAKER_TITLES = (
    "owner", "founder", "co-founder", "president", "ceo", "principal",
    "partner", "general manager", "operations manager", "practice manager",
    "office manager", "marketing director", "marketing manager",
    "director of marketing", "vice president", "vp ", "managing director",
)


ROLE_HINT = re.compile(
    r"\b(owner|founder|president|ceo|cfo|coo|cto|principal|partner|manager|"
    r"director|supervisor|superintendent|foreman|estimator|specialist|"
    r"consultant|coordinator|representative|rep|sales|marketing|operations|"
    r"office|project|account|service|technician|installer|inspector|"
    r"vice president|vp|executive|lead|head of|chief)\b", re.I)


def title_looks_like_role(text: str) -> bool:
    """True when the text following a name reads like a job title.

    A name with no role nearby is usually a nav link or a page heading, not
    a person — requiring a role is the cheapest high-precision filter.
    """
    return bool(ROLE_HINT.search(text[:160]))


def _strip_code(html: str) -> str:
    """Remove script/style/comments BEFORE any text regex.

    Skipping this is how you end up with contacts named 'return value instan'
    whose title is CEO — minified JS read as prose.
    """
    html = re.sub(r"(?is)<script\b.*?</script>", " ", html)
    html = re.sub(r"(?is)<style\b.*?</style>", " ", html)
    html = re.sub(r"(?s)<!--.*?-->", " ", html)
    return html


def _text(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"(?s)<[^>]+>", " ", _strip_code(html)))


class ProfileCollector:
    """Fetches a business's public pages and emits observations.

    Only signals the user CONFIRMED are collected; everything else is skipped
    even if the data is sitting right there in the HTML.
    """

    def __init__(self, state, confirmed: set[str] | None = None, timeout: float = 12.0):
        self.state = state
        self.confirmed = confirmed if confirmed is not None else set()
        self.timeout = timeout
        self._client: httpx.AsyncClient | None = None

    def wants(self, code: str) -> bool:
        return code in self.confirmed

    async def __aenter__(self):
        self._client = httpx.AsyncClient(
            timeout=TIMEOUT, follow_redirects=True,
            headers={"User-Agent": random.choice(USER_AGENTS),
                     "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
        )
        return self

    async def __aexit__(self, *exc):
        if self._client:
            await self._client.aclose()

    async def _get(self, url: str) -> str:
        return (await self._get_status(url))[1]

    async def _get_status(self, url: str) -> tuple[int, str]:
        """(status, text). Status 0 means the request itself failed — which
        is "could not check", not "nothing there"."""
        try:
            resp = await self._client.get(url)
        except (httpx.HTTPError, ValueError) as e:
            logger.debug(f"fetch failed {url}: {e}")
            return 0, ""
        if resp.status_code != 200:
            return resp.status_code, ""
        ctype = resp.headers.get("content-type", "")
        if "html" not in ctype and "xml" not in ctype and "text" not in ctype:
            return resp.status_code, ""
        return resp.status_code, resp.text

    async def _resolve_site(self, domain: str) -> tuple[str, str]:
        """Return (working base url, homepage html), or ("", "") if none work.

        Tries https/http and bare/www variants — a plain https guess marks
        plenty of live, real small-business sites "unreachable" simply
        because they never got a TLS cert, or only answer on www.
        """
        for base in (
            f"https://{domain}", f"https://www.{domain}",
            f"http://{domain}", f"http://www.{domain}",
        ):
            html = await self._get(base)
            if html:
                return base, html
        return "", ""

    async def _first_present(self, site: str, paths) -> tuple[str, str]:
        """Return (url, html) for the first path that returns content."""
        for path in paths:
            url = f"{site}{path}"
            html = await self._get(url)
            if html and len(html) > 500:
                return url, html
        return "", ""

    # ── individual detectors ──

    def detect_agency(self, html: str, domain: str) -> tuple[str, float, str] | None:
        """Find the agency credited in the footer. (name, confidence, url)."""
        cleaned = _strip_code(html)
        m = re.search(r"(?is)<footer\b.*?</footer>", cleaned)
        region = m.group(0) if m else cleaned[-12000:]

        best = None
        for link in re.finditer(r'(?is)<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', region):
            href, anchor = link.group(1), re.sub(r"(?s)<[^>]+>", " ", link.group(2))
            anchor = re.sub(r"\s+", " ", anchor).strip()
            if not href.startswith("http"):
                continue
            host = (urlparse(href).netloc or "").lower().replace("www.", "")
            if not host or host.endswith(domain) or domain.endswith(host):
                continue
            if any(b in href.lower() or b in host for b in BENIGN_HOSTS):
                continue
            if any(v in host for v in PLATFORM_VENDORS):
                continue  # a software platform, not an agency (see detect_platform)
            if not anchor or len(anchor) > 80:
                continue

            # Context = the ~120 chars before the link, where credits live.
            start = max(0, link.start() - 120)
            context = re.sub(r"(?s)<[^>]+>", " ", region[start:link.start()])
            blob = f"{context} {anchor}"

            if STRONG_CREDIT.search(blob):
                conf = 0.9
            elif DESCRIPTIVE_CREDIT.search(anchor):
                conf = 0.75
            else:
                conf = 0.35  # a bare link — do not record
            if conf >= RECORD_FLOOR and (best is None or conf > best[1]):
                snippet = re.sub(r"\s+", " ", blob).strip()[-160:]
                best = (anchor[:80], conf, href, snippet)
        return best

    def detect_platform(self, html: str) -> tuple[str, str, str] | None:
        """A software vendor's website product credited in the page:
        (vendor label, href, evidence snippet)."""
        cleaned = _strip_code(html)
        for link in re.finditer(r'(?is)<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', cleaned):
            href = link.group(1)
            host = (urlparse(href).netloc or "").lower()
            for needle, label in PLATFORM_VENDORS.items():
                if needle in host:
                    start = max(0, link.start() - 120)
                    ctx = re.sub(r"(?s)<[^>]+>", " ", cleaned[start:link.end()])
                    return label, href, re.sub(r"\s+", " ", ctx).strip()[-160:]
        return None

    def detect_tech(self, html: str) -> list[str]:
        found = []
        for name, patterns in TECH_FINGERPRINTS.items():
            if any(re.search(p, html, re.I) for p in patterns):
                found.append(name)
        return sorted(found)

    @staticmethod
    def _any(html: str, patterns) -> bool:
        return any(re.search(p, html, re.I) for p in patterns)

    @staticmethod
    def _match(html: str, patterns) -> str:
        """The first matching snippet (with a little context), or ''."""
        for p in patterns:
            m = re.search(p, html, re.I)
            if m:
                return html[max(0, m.start() - 30):m.end() + 30].replace("\n", " ")
        return ""

    def detect_people(self, html: str) -> list[dict]:
        """Names + titles from a team page. Conservative on purpose."""
        text_html = _strip_code(html)
        people, seen = [], set()
        # Name in a heading, title in the nearby text.
        for m in re.finditer(
            r"(?is)<(h[1-5]|strong|b)[^>]*>\s*([A-Z][a-z'\-]+(?:\s+[A-Z]\.?)?\s+"
            r"[A-Z][a-zA-Z'\-]+)\s*</\1>(?=(.{0,220}))", text_html
        ):
            # NOTE the lookahead above: capturing the trailing context normally
            # would CONSUME it, so finditer would skip every person whose entry
            # fell inside the previous person's 220-char window.
            name = re.sub(r"\s+", " ", m.group(2)).strip()
            # Bound the context at the NEXT heading, in raw HTML, before
            # stripping tags — otherwise one member's role bleeds into the
            # next member's entry.
            raw_after = m.group(3)
            nxt = re.search(r"(?i)<(h[1-5]|strong|b)\b", raw_after)
            if nxt:
                raw_after = raw_after[: nxt.start()]
            after = html_unescape(re.sub(r"(?s)<[^>]+>", " ", raw_after))
            after = re.sub(r"\s+", " ", after).strip()
            if name.lower() in seen or len(name) > 45:
                continue
            # Reject obvious non-names
            if re.search(r"\d|@|\bthe\b|\bour\b|\bwe\b", name, re.I):
                continue
            # Reject headings that merely LOOK like names. Every token must be
            # plausibly a name part; one business word disqualifies the whole
            # match ("Request Service", "Baker History", "Commercial Services").
            tokens = [t.strip(".,'-").lower() for t in name.split()]
            if any(t in NON_NAME_WORDS for t in tokens):
                continue
            # A real contact needs a title that reads like a role; a bare
            # heading with no role text is almost always navigation.
            if not title_looks_like_role(after):
                continue
            title = ""
            low = after.lower()
            for t in DECISION_MAKER_TITLES:
                if t in low:
                    idx = low.index(t)
                    title = after[idx:idx + 60].strip(" ,.|-—·")
                    break
            if not title:
                m2 = re.match(r"[\s,|\-–—·]*([A-Za-z][A-Za-z /&'\-]{2,45})", after)
                if m2:
                    title = m2.group(1).strip()
            seen.add(name.lower())
            parts = name.split()
            people.append({
                "first_name": parts[0], "last_name": " ".join(parts[1:]),
                "title": title[:80],
                "is_decision_maker": any(t in title.lower() for t in DECISION_MAKER_TITLES),
            })
            if len(people) >= 12:
                break
        return people

    # ── the stage itself ──

    @staticmethod
    def site_mentions_business(html: str, name: str) -> bool | None:
        """Does this page belong to the business? None when there's no name to test.

        A listing's domain can lapse and be taken over (one real HVAC listing's
        domain now serves a gambling spam page). Signals read from someone else's
        page must not be attributed to the business, so a page that never
        mentions the business's distinctive name words is treated as foreign.
        """
        stop = {"inc", "llc", "ltd", "the", "and", "services", "service", "company",
                "co", "limited", "partnership", "corp", "group"}
        words = [w for w in re.findall(r"[a-z0-9']+", (name or "").lower())
                 if len(w) > 2 and w not in stop]
        if not words:
            return None
        text = _text(html).lower()
        found = sum(1 for w in words if w in text)
        return found >= max(1, len(words) - 1)

    async def profile_company(self, company_id: str, domain: str,
                              name: str = "") -> list[dict]:
        """Collect every confirmed profile signal for one business."""
        obs = await self._profile_company(company_id, domain)
        if name and obs and getattr(self, "_last_home", ""):
            if self.site_mentions_business(self._last_home, name) is False:
                for o in obs:
                    o["verification"] = "UNCERTAIN"
                    o["confidence"] = min(float(o.get("confidence") or 0), 0.3)
                    o["evidence"] = (f"SITE IDENTITY UNCONFIRMED: the page at this domain "
                                     f"never mentions '{name}' — it may no longer belong to "
                                     f"the business. " + (o.get("evidence") or ""))[:500]
        return obs

    async def _profile_company(self, company_id: str, domain: str) -> list[dict]:
        obs: list[dict] = []
        self._last_home = ""
        domain = domain.lower().replace("www.", "").strip("/")

        def add(code, *, num=None, text="", conf=1.0, url="", verification="",
                evidence=""):
            """Record one fact. Every row says how it was established:
            VERIFIED (seen directly, evidence attached), UNCERTAIN (inferred,
            usually "not found on the pages checked"), or UNAVAILABLE (could
            not be checked — never counted as a positive signal)."""
            if not self.wants(code):
                return
            obs.append({
                "signal_code": code, "company_id": company_id, "collector": "profile",
                "value_num": num, "value_text": text, "confidence": conf,
                "evidence_url": url or site,
                "verification": verification or ("VERIFIED" if conf >= 0.75 else "UNCERTAIN"),
                "evidence": evidence,
            })

        site, home = await self._resolve_site(domain)
        if not home:
            # A failure IS an observation — silent failures look like clean results.
            logger.info(f"profile: {domain} unreachable")
            return obs
        self._last_home = home

        has_gtm = bool(re.search(r"googletagmanager\.com/gtm\.js", home, re.I))
        hidden_note = (" Tag Manager is installed, so tags it loads at runtime are "
                       "invisible to an HTML check." if has_gtm else "")

        # Ad tags. A tag proves the business has wired up that ad platform;
        # it does not prove a campaign is live today. And "not in the
        # homepage HTML" is not "not advertising" — so absence is UNCERTAIN.
        for code, patterns, what in (
            ("RUNNING_GOOGLE_ADS", GOOGLE_ADS, "Google Ads conversion tag"),
            ("RUNNING_META_ADS", META_PIXEL, "Meta (Facebook) pixel"),
        ):
            hit = self._match(home, patterns)
            if hit:
                add(code, num=1, conf=0.8, verification="VERIFIED",
                    text=f"{what} installed",
                    evidence=f"{what} found in homepage HTML: …{hit}… "
                             "(tag present; does not prove a campaign is live)")
            else:
                add(code, num=0, conf=0.5, verification="UNCERTAIN",
                    evidence=f"No {what} in homepage HTML.{hidden_note}")

        # Platform + tooling
        tech = self.detect_tech(home)
        platform = self.detect_platform(home)
        if platform:
            tech = sorted(set(tech) | {platform[0]})
        if tech:
            add("TECH_STACK", text=", ".join(tech), conf=0.9,
                verification="VERIFIED",
                evidence="Fingerprints in homepage HTML"
                         + (f"; footer credit: “{platform[2]}”" if platform else ""))

        # Structured data gap — a fact about the homepage HTML as served.
        ld = re.search(r'application/ld\+json', home, re.I)
        has_schema = bool(ld and re.search(r'"@type"', home))
        add("NO_SCHEMA_MARKUP", num=0 if has_schema else 1, conf=0.85,
            verification="VERIFIED",
            evidence=("Homepage HTML contains JSON-LD with @type" if has_schema else
                      "Homepage HTML contains no JSON-LD (application/ld+json) block"))

        # Booking gap: look at the homepage AND the contact/quote pages
        # before saying anything; even then absence is only UNCERTAIN.
        curl, chtml = await self._first_present(site, CONTACT_PATHS)
        booking = self._match(home, BOOKING_HINTS) or self._match(chtml, BOOKING_HINTS)
        if booking:
            add("NO_ONLINE_BOOKING", num=0, conf=0.85, verification="VERIFIED",
                evidence=f"Booking/scheduling hint found: …{booking}…")
        else:
            checked = site + (f" and {curl}" if curl else "")
            add("NO_ONLINE_BOOKING", num=1, conf=0.5, verification="UNCERTAIN",
                evidence=f"No booking widget or scheduling link on {checked}. "
                         "Other pages, or a widget injected by script, were not checked.")

        # Incumbent agency — the compounding signal. Platforms are excluded
        # in detect_agency; they are recorded in TECH_STACK above.
        agency = self.detect_agency(home, domain)
        if agency:
            add("INCUMBENT_AGENCY", text=agency[0], conf=agency[1], url=agency[2],
                verification="VERIFIED" if agency[1] >= 0.9 else "UNCERTAIN",
                evidence=f"Footer credit: “{agency[3]}”")

        # robots.txt → AI-crawler and search-engine access
        if self.wants("BLOCKS_AI_CRAWLERS") or self.wants("SEARCH_ENGINES_BLOCKED"):
            rurl = f"{site}/robots.txt"
            status, robots = await self._get_status(rurl)
            if status == 0 or status >= 500:
                for code in ("BLOCKS_AI_CRAWLERS", "SEARCH_ENGINES_BLOCKED"):
                    add(code, num=None, conf=0.0, url=rurl, verification="UNAVAILABLE",
                        evidence=f"robots.txt could not be fetched (status {status or 'no response'})")
            else:
                # A 404 robots.txt means no restrictions at all.
                ai = [(b, ev) for b in AI_CRAWLERS
                      for blocked, ev in [robots_full_block(robots, b)] if blocked]
                add("BLOCKS_AI_CRAWLERS", num=1 if ai else 0, conf=0.95, url=rurl,
                    verification="VERIFIED",
                    text=", ".join(b for b, _ in ai),
                    evidence=(f"robots.txt blocks {', '.join(b for b, _ in ai)} "
                              f"from the whole site ({ai[0][1]})" if ai else
                              f"robots.txt (HTTP {status}) does not block any AI crawler "
                              "from the whole site"))
                se = [(b, ev) for b in SEARCH_CRAWLERS
                      for blocked, ev in [robots_full_block(robots, b)] if blocked]
                add("SEARCH_ENGINES_BLOCKED", num=1 if se else 0, conf=0.95, url=rurl,
                    verification="VERIFIED",
                    text=", ".join(b for b, _ in se),
                    evidence=(f"robots.txt blocks {', '.join(b for b, _ in se)} from the "
                              f"whole site ({se[0][1]})" if se else
                              f"robots.txt (HTTP {status}) lets Google and Bing crawl the site"))

        # sitemap.xml → size + blog freshness
        if self.wants("SITE_PAGE_COUNT") or self.wants("BLOG_STALE"):
            await self._sitemap_signals(site, add)

        # contact form — reaches the business without needing an email at all
        if self.wants("CONTACT_FORM_URL"):
            if re.search(r"(?is)<form\b", _strip_code(home)):
                add("CONTACT_FORM_URL", text=site, url=site, conf=0.9,
                    verification="VERIFIED", evidence="<form> element on the homepage")
            elif chtml and re.search(r"(?is)<form\b", _strip_code(chtml)):
                add("CONTACT_FORM_URL", text=curl, url=curl, conf=0.9,
                    verification="VERIFIED", evidence=f"<form> element on {curl}")

        # careers page → hiring intent
        if self.wants("HIRING_ROLE"):
            curl, chtml = await self._first_present(site, CAREERS_PATHS)
            if chtml:
                roles = []
                for m in re.finditer(
                    r"(?is)<(h[2-5]|a|li)[^>]*>\s*([^<]{6,70})\s*</\1>", _strip_code(chtml)
                ):
                    t = re.sub(r"\s+", " ", m.group(2)).strip()
                    if re.search(r"\b(hiring|apply|position|opening|wanted|"
                                 r"technician|installer|sales|manager|foreman|"
                                 r"estimator|crew|representative)\b", t, re.I):
                        if t.lower() not in [r.lower() for r in roles]:
                            roles.append(t)
                    if len(roles) >= 3:
                        break
                for r in roles:
                    add("HIRING_ROLE", text=r, url=curl, conf=0.6,
                        verification="UNCERTAIN",
                        evidence=f"Heading/link text on careers page matched a role "
                                 f"pattern: “{r}” (may be a stale or generic listing)")

        # team page → people
        if self.wants("CONTACT_FOUND") or self.wants("DECISION_MAKER_TITLE"):
            turl, thtml = await self._first_present(site, TEAM_PATHS)
            if thtml:
                for person in self.detect_people(thtml):
                    label = f"{person['first_name']} {person['last_name']}"
                    shown = f"{label} — {person['title']}" if person["title"] else label
                    ev = (f"Name in a heading on {turl} with role text nearby: “{shown}”. "
                          "Scraped, not registry-confirmed.")
                    add("CONTACT_FOUND", text=shown, url=turl, conf=0.6,
                        verification="UNCERTAIN", evidence=ev)
                    if person["is_decision_maker"]:
                        add("DECISION_MAKER_TITLE", text=f"{label} — {person['title']}",
                            url=turl, conf=0.6, verification="UNCERTAIN", evidence=ev)

        return obs

    async def _sitemap_signals(self, site: str, add) -> None:
        """SITE_PAGE_COUNT and BLOG_STALE from the sitemap.

        Freshness is judged from BLOG/POST URLs only. The newest ``lastmod``
        across the whole sitemap says nothing about a blog — a single page
        edit makes an abandoned blog look active, and a site with no blog at
        all must not be called a stale one.
        """
        smurl = f"{site}/sitemap.xml"
        status, sm = await self._get_status(smurl)
        if not sm:
            for code in ("SITE_PAGE_COUNT", "BLOG_STALE"):
                add(code, num=None, conf=0.0, url=smurl, verification="UNAVAILABLE",
                    evidence=f"No readable sitemap.xml (HTTP {status or 'no response'})")
            return

        # (loc, lastmod) pairs, following one level of sitemap index.
        def entries(xml: str) -> list[tuple[str, str]]:
            return re.findall(
                r"<loc>\s*([^<\s]+)\s*</loc>(?:\s*<lastmod>\s*(\d{4}-\d{2}-\d{2}))?", xml)

        urls: list[tuple[str, str]] = []
        post_urls: list[tuple[str, str]] = []
        complete = True
        if "<sitemapindex" in sm:
            children = [loc for loc, _ in entries(sm)]
            for child in children[:8]:
                cxml = await self._get(child)
                if not cxml:
                    complete = False
                    continue
                rows = entries(cxml)
                urls += rows
                if re.search(r"(post|blog|news|article)[^/]*sitemap", child, re.I):
                    post_urls += rows
            if len(children) > 8:
                complete = False
        else:
            urls = entries(sm)
        post_urls += [(u, d) for u, d in urls if BLOG_URL_HINT.search(u)
                      and (u, d) not in post_urls]

        if urls:
            add("SITE_PAGE_COUNT", num=len(urls), url=smurl, conf=0.9 if complete else 0.6,
                verification="VERIFIED" if complete else "UNCERTAIN",
                evidence=f"{len(urls)} URLs listed in the sitemap"
                         + ("" if complete else " (some child sitemaps unread — partial count)"))

        dated = [d for _, d in post_urls if d]
        if not post_urls:
            add("BLOG_STALE", num=None, conf=0.0, url=smurl, verification="UNAVAILABLE",
                text="no blog found",
                evidence="Sitemap lists no blog/news/post URLs — the site has no "
                         "detectable blog, so it cannot be called stale")
        elif not dated:
            add("BLOG_STALE", num=None, conf=0.0, url=smurl, verification="UNAVAILABLE",
                text="blog has no dates",
                evidence=f"{len(post_urls)} blog URLs in the sitemap but none carry a lastmod date")
        else:
            newest = max(dated)
            try:
                age = (datetime.now(timezone.utc).date()
                       - datetime.strptime(newest, "%Y-%m-%d").date()).days
            except ValueError:
                return
            add("BLOG_STALE", num=1 if age > BLOG_STALE_DAYS else 0, conf=0.85,
                url=smurl, verification="VERIFIED",
                text=f"newest post {newest} ({age} days ago)",
                evidence=f"Newest lastmod among {len(post_urls)} blog/post URLs is "
                         f"{newest}; stale means > {BLOG_STALE_DAYS} days")

    async def _mark_checked(self, company_id: str):
        try:
            await self.state.mark_company_profiled(company_id)
        except Exception as e:
            logger.debug(f"mark_company_profiled failed for {company_id}: {e}")

    async def run(self, companies: list[dict], run_id: str = "") -> int:
        """Profile many businesses, flushing observations after each one.

        Flush-per-item is deliberate: the observations are the asset, and a
        long run that dies must not take them with it.
        """
        total = 0
        for company in companies:
            domain = (company.get("domain") or "").strip()
            if not domain:
                continue
            try:
                obs = await self.profile_company(company["id"], domain,
                                                 name=company.get("name") or "")
            except Exception as e:
                logger.warning(f"profile failed for {domain}: {e}")
                await self._mark_checked(company["id"])
                continue
            # Marked regardless of outcome — an unreachable site still counts
            # as checked, or the same handful gets retried every cycle
            # forever instead of rotating through the rest of the backlog.
            await self._mark_checked(company["id"])
            if obs:
                total += await self.state.add_observations(obs, run_id=run_id)
                logger.info(f"profile: {domain} → {len(obs)} observation(s)")
            await asyncio.sleep(random.uniform(0.4, 1.2))
        return total


async def profile_companies(state, companies: list[dict]) -> tuple[int, str]:
    """Convenience entry point: opens a run, profiles, closes the run."""
    from harvey.signals import seed_signal_catalog
    await seed_signal_catalog(state)
    confirmed = await state.confirmed_signal_codes()
    if not confirmed:
        logger.warning(
            "profile: no signals confirmed yet — confirm signals first "
            "(nothing is collected until you choose what matters)."
        )
        return 0, ""
    run_id = await state.start_run("profile", provider="http")
    try:
        async with ProfileCollector(state, confirmed) as collector:
            n = await collector.run(companies, run_id=run_id)
        await state.finish_run(run_id, records=n, cost_usd=0.0)
        return n, run_id
    except Exception as e:
        await state.finish_run(run_id, status="failed", error=str(e))
        raise
