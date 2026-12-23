#!/usr/bin/env python3
"""Scrape Workday career sites for India based jobs that match keywords.

Source of sites: https://github.com/kalil0321/ats-scrapers/blob/main/ats-companies/workday.csv
(columns: name,slug,url - url looks like https://{tenant}.wdN.myworkdayjobs.com/{site}).

How it works, per career site:
  1. One probe request (no search text) returns the site's facets. From them we find the
     India filter: the "country" facet value "India", or - when the site has no country
     facet - every "locations" facet value that names India or an Indian city.
  2. For every keyword, one search (searchText=<keyword> + the India filter) is paginated.
     Sites with no India jobs are dropped after step 1, so most sites cost a single request.
  3. Hits are checked against the keywords (see --match), then the posting detail is
     fetched for the matches to get the full location list, posting date and description.

Keywords are an argument, never hard coded in the logic:
    python3 workday_india_jobs.py --keywords "sre,devops,kubernetes,terraform"

Requires: pip install httpx
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import csv
import html
import io
import json
import random
import re
import sqlite3
import sys
import time
import webbrowser
import zlib
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import httpx

CSV_URL = "https://raw.githubusercontent.com/kalil0321/ats-scrapers/main/ats-companies/workday.csv"
CSV_PATH = Path(__file__).resolve().parent / "workday.csv"  # local copy of CSV_URL, downloaded once
# posting details of earlier runs. Outside the project on purpose: SQLite fails ("disk I/O error") on cloud-synced folders
CACHE_PATH = Path.home() / ".cache" / "mncs-jobs-scraper" / "workday-details.sqlite"
# comma separates keywords, "|" separates alternative spellings of one keyword (the first one is its label)
DEFAULT_KEYWORDS = "sre|site reliability,devops|dev ops|devsecops,kubernetes|k8s"
PAGE_LIMIT = 20  # Workday rejects larger values with HTTP 400.
RESULT_CAP = 2000  # Workday reports at most 2000 hits per query.
RETRY_STATUSES = {403, 429, 502, 503, 504}
MAX_RETRIES = 3
PARTIAL = "partial: "  # prefix of a failure reason when only some requests of a site failed
# a probe failing like this is usually permanent (private / retired / not a career site), but it is never remembered
# between runs: Baxter (585 jobs) was reported as HTTP 401 on every run, yet answers fine without the cache. The rescue
# job tries these sites again from another IP address.
PERMANENT_FAILURES = {"HTTP 401", "HTTP 403", "HTTP 404", "HTTP 422"}
BUDGET_REASON = "time budget reached"  # failure reason of a request / site cut off by --max-minutes
AUDIT_DAYS = 7  # a site judged to have no India jobs is double-checked (AUDIT_TERMS searches) once in this many days
AUDIT_TERMS = ("India", "Bangalore", "Hyderabad")
# A site that answers 403 ("permission denied": private) or 404 ("not found": renamed / retired) may sit on a tenant that
# has other, public career sites. The tenant's robots.txt lists them (Sitemap: https://host/<SiteId>/siteMap.xml).
DISCOVER_FAILURES = {"HTTP 403", "HTTP 404"}
ROBOTS_DAYS = 7  # how long a tenant's site list from robots.txt is remembered
SITEMAP_RE = re.compile(r"^Sitemap:\s*https://[^/\s]+/([^/\s]+)/siteMap\.xml", re.IGNORECASE | re.MULTILINE)
MAX_429_WAITS = 12  # a rate-limited request waits and retries this many times before it gives up
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"

URL_RE = re.compile(r"^https://(?P<tenant>[^.]+)\.(?P<instance>wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?(?P<site>[^/?#]+)")
# "myworkdaysite" tenants share one host per instance; the tenant is in the path: https://wd1.myworkdaysite.com/recruiting/wf/WellsFargoJobs
SHARED_URL_RE = re.compile(r"^https://(?P<instance>wd\d+)\.myworkdaysite\.com/(?:[a-z]{2}-[A-Z]{2}/)?recruiting/(?P<tenant>[^/?#]+)/(?P<site>[^/?#]+)")

INDIA_CITIES = [
    "India", "Bangalore", "Bengaluru", "Bangaluru", "Bengalooru", "Banglore", "Hyderabad", "Pune",
    "Chennai", "Mumbai", "Navi Mumbai", "Thane", "Gurgaon", "Gurugram", "Grugram", "Gurgoan", "Noida", "Greater Noida", "Delhi", "New Delhi", "Faridabad",
    "Ghaziabad", "Manesar", "Kolkata", "Calcutta", "Ahmedabad", "Gandhinagar", "Vadodara",
    "Surat", "Kochi", "Cochin", "Trivandrum", "Thiruvananthapuram", "Coimbatore", "Madurai",
    "Mysore", "Mysuru", "Mangalore", "Mangaluru", "Hubli", "Belgaum", "Jaipur", "Chandigarh",
    "Mohali", "Panchkula", "Indore", "Bhopal", "Nagpur", "Nashik", "Pimpri", "Chinchwad",
    "Lucknow", "Kanpur", "Bhubaneswar", "Bhubaneshwar", "Visakhapatnam", "Vizag", "Vijayawada",
    "Guwahati", "Patna", "Ranchi", "Dehradun", "Goa", "Pondicherry", "Puducherry", "Sriperumbudur",
    "Oragadam", "Tirupati", "Hosur", "Whitefield", "Electronic City",
    # states: some tenants label a location only by state (Sandoz: "Telangana (Sandoz)", no "India" and no city)
    "Telangana", "Karnataka", "Maharashtra", "Tamil Nadu", "Kerala", "Gujarat", "Rajasthan", "Uttar Pradesh", "Haryana",
    "West Bengal", "Andhra Pradesh", "Madhya Pradesh", "Odisha", "Jharkhand", "Chhattisgarh", "Uttarakhand",
    "Himachal Pradesh", "Kalwe",
]
INDIA_LOCATION_RE = re.compile(
    r"(?<![A-Za-z])(?:" + "|".join(re.escape(c) for c in INDIA_CITIES) + r")(?![A-Za-z])"
    r"|^(?-i:IND)(?:[\s\-_,:]|$)",  # not bare "IN": that is Indiana ("IN - Indianapolis")
    re.IGNORECASE,
)
# facet parameter or label that says "this facet lists places" (some tenants name the parameter "a", "b", ...)
INDIA_WORD_RE = re.compile(r"(?<![A-Za-z])India(?![A-Za-z])", re.IGNORECASE)
NON_PLACE_FACET_RE = re.compile(r"remote|worker|time ?type|skill|schedule|shift", re.IGNORECASE)
PLACE_FACET_RE = re.compile(r"locat|countr|region|state|city|office|site|geograph|primary|campus", re.IGNORECASE)
TAG_RE = re.compile(r"<[^>]+>")


# --------------------------------------------------------------------------- models
@dataclass
class Site:
    name: str
    url: str
    tenant: str
    instance: str
    site: str

    @property
    def shared(self) -> bool:
        """True for a myworkdaysite.com site (host shared by many tenants), False for tenant.wdN.myworkdayjobs.com."""
        return ".myworkdaysite.com/" in self.url

    @property
    def base(self) -> str:
        if self.shared:
            return f"https://{self.instance}.myworkdaysite.com"
        return f"https://{self.tenant}.{self.instance}.myworkdayjobs.com"

    @property
    def web(self) -> str:
        """Prefix of a posting's web address (the externalPath of the posting follows it)."""
        return f"{self.base}/recruiting/{self.tenant}/{self.site}" if self.shared else f"{self.base}/{self.site}"

    @property
    def api(self) -> str:
        return f"{self.base}/wday/cxs/{self.tenant}/{self.site}"


@dataclass
class Job:
    company: str
    site: str
    title: str
    location: str
    posted: str
    req_id: str
    url: str
    keywords: set[str] = field(default_factory=set)
    in_title: bool = False
    time_type: str = ""
    remote_type: str = ""
    external_path: str = ""
    description: str = ""


# --------------------------------------------------------------------------- helpers
def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def ensure_local_csv(refresh: bool = False) -> Path:
    """The default sites list is the local workday.csv next to this script; download it when missing."""
    if refresh or not CSV_PATH.exists():
        log(f"downloading {CSV_URL} -> {CSV_PATH}")
        CSV_PATH.write_bytes(httpx.get(CSV_URL, follow_redirects=True, timeout=60).raise_for_status().content)
    return CSV_PATH


def load_sites(source: str) -> list[Site]:
    """Read the Workday CSV from a local path or an http(s) URL."""
    if source.startswith(("http://", "https://")):
        text = httpx.get(source, follow_redirects=True, timeout=60).raise_for_status().text
    else:
        text = Path(source).expanduser().read_text(encoding="utf-8")
    sites: list[Site] = []
    seen: set[str] = set()
    for row in csv.DictReader(io.StringIO(text)):
        url = (row.get("url") or "").strip()
        m = URL_RE.match(url) or SHARED_URL_RE.match(url)
        if not m:
            continue
        key = f"{m['tenant']}.{m['instance']}/{m['site']}".lower() + ("#shared" if ".myworkdaysite.com/" in url else "")
        if key in seen:
            continue
        seen.add(key)
        sites.append(Site(row.get("name", "").strip() or m["tenant"], url, m["tenant"], m["instance"], m["site"]))
    return sites


def keyword_regex(keyword: str) -> re.Pattern[str]:
    # whole-word match so "sre" does not hit "Sreeram"; spaces in a keyword match any whitespace
    parts = [re.escape(p) for p in keyword.split()]
    return re.compile(r"(?<![A-Za-z0-9])" + r"\s+".join(parts) + r"(?![A-Za-z0-9])", re.IGNORECASE)


REL_POSTED_RE = re.compile(r"(?:posted\s+)?(today|yesterday|(\d+)\+?\s+days?\s+ago)", re.IGNORECASE)


def posted_date(posted: str) -> date | None:
    """Absolute date of a posting: 'YYYY-MM-DD' (job detail) or 'Posted 3 Days Ago' (listing)."""
    posted = (posted or "").strip()
    if re.match(r"\d{4}-\d{2}-\d{2}", posted):
        try:
            return date.fromisoformat(posted[:10])
        except ValueError:
            return None
    m = REL_POSTED_RE.search(posted)
    if not m:
        return None
    word = m.group(1).lower()
    days = 0 if word == "today" else 1 if word == "yesterday" else int(m.group(2))
    return date.today() - timedelta(days=days)


def too_old(posted: str, max_days: int) -> bool:
    """True when the posting date is known and older than max_days (0 = no limit)."""
    d = posted_date(posted)
    return bool(max_days) and d is not None and (date.today() - d).days > max_days


def html_to_text(value: str) -> str:
    text = html.unescape(value)
    text = TAG_RE.sub(" ", text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def walk_facets(facets: list[dict], parent: str = ""):
    """Yield (facetParameter, facetDescriptor, value) for every leaf value, descending into groups."""
    for facet in facets or []:
        if not isinstance(facet, dict):
            continue
        param = facet.get("facetParameter") or parent
        for value in facet.get("values") or []:
            if not isinstance(value, dict):
                continue
            if "facetParameter" in value or "values" in value:
                yield from walk_facets([value], param)
            elif value.get("id"):
                yield param, facet.get("descriptor") or "", value


def india_filter(facets: list[dict]) -> tuple[dict[str, list[str]], int]:
    """Build the appliedFacets that restrict a query to India.

    Returns (applied_facets, india_job_count). Empty dict means the site has no India jobs
    (or exposes no usable location facet).
    """
    country: dict[str, list[tuple[str, int]]] = {}
    location: dict[str, list[tuple[str, int]]] = {}
    other: dict[str, list[tuple[str, int]]] = {}  # last resort, e.g. "Owens & Minor India Private Limited"
    for param, label, value in walk_facets(facets):
        desc = str(value.get("descriptor") or "").strip()
        count = int(value.get("count") or 0)
        key = f"{param} {label}"
        if desc.lower() in ("india", "republic of india") or (
                "country" in key.lower() and desc.lower() in ("in", "ind")):
            country.setdefault(param, []).append((value["id"], count))
        elif PLACE_FACET_RE.search(key) and "remote" not in key.lower() and INDIA_LOCATION_RE.search(desc):
            location.setdefault(param, []).append((value["id"], count))
        elif INDIA_WORD_RE.search(desc) and not NON_PLACE_FACET_RE.search(key):
            other.setdefault(param, []).append((value["id"], count))
    chosen = country or location or other  # country facet is exact; cities, then any "India" value, as fallbacks
    if not chosen:
        return {}, 0
    applied = {p: [i for i, _ in vals] for p, vals in chosen.items()}
    # ids under different params are alternatives; use the biggest count as the estimate
    total = max(sum(c for _, c in vals) for vals in chosen.values())
    return (applied, total) if total > 0 else ({}, 0)


# --------------------------------------------------------------------------- detail cache
class DetailCache:
    """On-disk cache of fetched posting details (location, date, req id, description), keyed by posting URL.
    Most requests of a run are these per-job fetches and postings stay online for weeks, so a repeat run only
    fetches postings it has not seen before. Entries older than `ttl_days` are ignored."""

    def __init__(self, path: Path | str, ttl_days: int = 14):
        self.ttl = ttl_days * 86400
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path))
        self._pending = 0
        self.db.execute("CREATE TABLE IF NOT EXISTS detail (url TEXT PRIMARY KEY, fetched REAL, data BLOB)")

    def get(self, url: str, max_age: float = 0) -> dict | None:
        row = self.db.execute("SELECT fetched, data FROM detail WHERE url=?", (url,)).fetchone()
        if not row or time.time() - row[0] > (max_age or self.ttl):
            return None
        try:
            return json.loads(zlib.decompress(row[1]))
        except (zlib.error, ValueError):
            return None

    def put(self, url: str, data: dict) -> None:
        self.db.execute("INSERT OR REPLACE INTO detail VALUES (?, ?, ?)",
                        (url, time.time(), zlib.compress(json.dumps(data).encode("utf-8"))))
        self._pending += 1
        if self._pending >= 200:  # save regularly: an interrupted run keeps what it fetched
            self.db.commit()
            self._pending = 0

    def close(self) -> None:
        self.db.execute("DELETE FROM detail WHERE fetched < ?", (time.time() - self.ttl,))
        self.db.commit()
        self.db.close()


# --------------------------------------------------------------------------- scraper
class Scraper:
    def __init__(self, keywords: list[str], match: str, concurrency: int, timeout: float, details: bool,
                 max_days: int = 0, rate: float = 0, cache: DetailCache | None = None, fetch_all_max: int = 0,
                 probe_days: float = 0, audit: bool = False, audit_days: float = AUDIT_DAYS,
                 keyword_shard: tuple[int, int] = (0, 1)):
        self.keyword_shard = keyword_shard  # (I, N): search only every N-th keyword from the I-th (see --keyword-shard)
        self.audit = audit  # double-check the sites judged to have no India jobs (see _audit_no_india)
        self.audit_days = audit_days  # ... but each site only once in this many days (the result is cached)
        self.cache = cache
        self.probe_days = probe_days  # skip the probe of a site that had no India jobs for this many days
        self.fetch_all_max = fetch_all_max  # sites with at most this many India jobs are listed once, not searched per keyword
        self.keywords = keywords
        self.max_days = max_days
        groups = [[a.strip() for a in k.split("|") if a.strip()] for k in keywords]
        self.queries = [(g[0], alt) for g in groups if g for alt in g]  # (label, search text)
        self.patterns = {g[0]: re.compile("|".join(keyword_regex(a).pattern for a in g), re.IGNORECASE)
                         for g in groups if g}
        self.match = match
        self.details = details
        self.sem = asyncio.Semaphore(concurrency)
        self.client = httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,  # dead tenants redirect to a maintenance page
            # Header set matters: in A/B tests against Workday, requests with httpx's default headers (or with only one of
            # Content-Type / Accept-Encoding set) got HTTP 429 on ~50% of requests even at 3 requests/s, while this exact
            # set (the same one urllib sends: explicit Content-Type, no compression) was never limited.
            headers={"User-Agent": UA, "Accept": "application/json", "Content-Type": "application/json",
                     "Accept-Encoding": "identity"},
            limits=httpx.Limits(max_connections=concurrency * 2, max_keepalive_connections=concurrency),
        )
        # Workday (behind Cloudflare) rate-limits per IP across ALL tenants, so pacing is shared by every request:
        # `rate` = max requests started per second (0 = unlimited); a 429 pauses everybody (_backoff).
        self.base_interval = self.interval = 1.0 / rate if rate > 0 else 0.0  # `rate` is the ceiling, see _backoff
        self._ok = 0
        self.known: set[str] = set()  # "tenant.instance/site" (lower case) of every site in the list (see discover_sites)
        self.deadline: float | None = None  # loop.time() after which no request is started (--max-minutes)
        self._recent: collections.deque[bool] = collections.deque(maxlen=40)  # last responses, True = HTTP 429
        self._next_slot = 0.0
        self._gate_until = 0.0
        self._penalty = 0.0
        self.failed: list[tuple[Site, str]] = []
        self.stats = {"sites": 0, "dead": 0, "no_india": 0, "with_india": 0, "bulk_sites": 0, "bulk_searched": 0,
                      "audit_hits": 0, "audit_cached": 0, "discovered": 0,
                      "probe_cached": 0,
                      "errors": 0, "jobs": 0,
                      "req_probe": 0, "req_search": 0, "req_detail": 0, "cache_hits": 0, "http_429": 0}

    async def close(self) -> None:
        await self.client.aclose()

    async def _pace(self) -> None:
        """Wait for our slot: spreads requests over time and holds them back while a rate-limit pause is active."""
        loop = asyncio.get_running_loop()
        now = loop.time()
        slot = max(self._next_slot, now, self._gate_until)
        self._next_slot = slot + self.interval
        if slot > now:
            await asyncio.sleep(slot - now)

    def _sporadic_429(self) -> bool:
        """True when 429s are rare among the recent responses (a few over the limit), not a sustained block."""
        return len(self._recent) >= 20 and sum(self._recent) / len(self._recent) < 0.25

    def _backoff(self, retry_after: str) -> None:
        """A 429 arrived. Rare ones (a few requests over the limit): a short pause and a slightly lower rate, the
        request itself is retried after its own delay. Sustained ones (a block): pause every request, the pause
        doubles (10s .. 120s) while 429s keep coming."""
        now = asyncio.get_running_loop().time()
        if self._sporadic_429():
            if now >= self._gate_until:
                self.interval = min(max(self.interval * 1.25, 0.1), 1.0)
                self._ok = 0
            wait = min(float(retry_after), 30.0) if retry_after.isdigit() else 1.0
            self._gate_until = max(self._gate_until, now + wait)
            return
        if now >= self._gate_until:  # a 429 from a request sent after the last pause ended: escalate
            self._penalty = min(max(self._penalty * 2, 10.0), 120.0)
            # slow down too (halve the rate, down to one request per 3s); speeds back up in _request()
            self.interval = min(max(self.interval * 2, 0.1), 3.0)
            self._ok = 0
        wait = max(float(retry_after) if retry_after.isdigit() else 0.0, self._penalty)
        if now + wait > self._gate_until + 1:  # one message per pause, not one per in-flight request
            log(f"  rate limited (HTTP 429): pausing all requests for {wait:.0f}s, "
                f"then at most {1 / self.interval:.1f} requests/s")
        self._gate_until = max(self._gate_until, now + wait)

    async def _request(self, method: str, url: str, **kw) -> tuple[httpx.Response | None, str]:
        """HTTP with retries. Returns (response, "") or (None, reason) when the site is unusable."""
        reason = "no response"
        attempt = waits_429 = 0
        while attempt < MAX_RETRIES:
            if self.deadline is not None and asyncio.get_running_loop().time() > self.deadline:
                return None, BUDGET_REASON  # a blocked IP must not keep in-flight sites alive for many minutes
            await self._pace()
            async with self.sem:
                try:
                    resp = await self.client.request(method, url, **kw)
                except httpx.HTTPError as exc:
                    resp = None
                    reason = type(exc).__name__
            if resp is not None:
                self._recent.append(resp.status_code == 429)
                if resp.status_code == 200:
                    self._penalty = self._penalty * 0.9 if self._penalty > 1 else 0.0  # recover slowly
                    self._ok += 1
                    if self._ok >= 30 and self.interval > self.base_interval:  # 30 clean requests: speed up 25%
                        self._ok = 0
                        self.interval = max(self.interval * 0.75, self.base_interval)
                    return resp, ""
                reason = f"HTTP {resp.status_code}"
                if resp.status_code in (301, 302, 303, 307, 308):
                    reason += " -> " + resp.headers.get("location", "")
                if resp.status_code == 429:
                    self.stats["http_429"] += 1
                    self._backoff(resp.headers.get("Retry-After", ""))
                    waits_429 += 1
                    if waits_429 >= MAX_429_WAITS:
                        return None, reason
                    if self._sporadic_429():  # this request waits a bit longer than the others (jittered)
                        await asyncio.sleep(random.uniform(0.5, 1.5) * min(2.0 ** (waits_429 - 1), 8.0))
                    continue  # the global pause happens in _pace(); a 429 does not use up a normal retry
                if resp.status_code not in RETRY_STATUSES:
                    return None, reason
                retry_after = resp.headers.get("Retry-After", "")
                await asyncio.sleep(min(30.0, float(retry_after) if retry_after.isdigit() else 2.0**attempt))
            else:
                await asyncio.sleep(2.0**attempt)
            attempt += 1
        return None, reason

    async def _search(self, site: Site, applied: dict, text: str, offset: int, limit: int) -> tuple[dict | None, str]:
        body = {"appliedFacets": applied, "limit": limit, "offset": offset, "searchText": text}
        self.stats["req_probe" if text == "" and limit == 1 else "req_search"] += 1
        resp, reason = await self._request("POST", f"{site.api}/jobs", json=body)
        if resp is None:
            return None, reason
        try:
            data = resp.json()
        except ValueError:
            return None, "invalid JSON"
        return (data, "") if isinstance(data, dict) else (None, "unexpected JSON")

    async def _search_all(self, site: Site, applied: dict, text: str) -> tuple[list[dict] | None, str]:
        """All postings of one query, or (None, reason); a failed later page is reported as a reason too."""
        if len(applied) > 1:
            # Workday ANDs different facet parameters (and ORs the ids of one), so filters that are alternatives
            # (the country and a city tree, or one tree per level) must be searched one by one: all together they
            # match nothing, and the site would look empty.
            parts = await asyncio.gather(*(self._search_all(site, {param: ids}, text) for param, ids in applied.items()))
            if all(postings is None for postings, _ in parts):
                return None, parts[0][1]
            merged: dict[str, dict] = {}
            for postings, _ in parts:
                for p in postings or []:
                    merged.setdefault(p.get("externalPath") or repr(p), p)
            return list(merged.values()), next((why for _, why in parts if why), "")
        first, reason = await self._search(site, applied, text, 0, PAGE_LIMIT)
        if first is None:
            return None, reason
        postings = list(first.get("jobPostings") or [])
        total = min(int(first.get("total") or 0), RESULT_CAP)
        offsets = range(PAGE_LIMIT, total, PAGE_LIMIT)
        pages = await asyncio.gather(*(self._search(site, applied, text, o, PAGE_LIMIT) for o in offsets))
        for page, why in pages:
            if page is None:
                reason = reason or why
            postings.extend((page or {}).get("jobPostings") or [])
        return postings, reason

    async def _keyword_paths(self, site: Site, applied: dict) -> tuple[set[str], bool]:
        """externalPath of every posting Workday's own search returns for any keyword; False when a search failed."""
        results = await asyncio.gather(*(self._search_all(site, applied, kw) for _, kw in self.queries))
        paths = {p.get("externalPath") for postings, _ in results for p in postings or []}
        return paths, all(postings is not None and not why for postings, why in results)

    async def _audit_no_india(self, site: Site) -> None:
        """Sites without an India filter value are skipped. Double-check with plain text searches (no filter): if
        one returns a job located in India, log it as AUDIT-HIT (the site's filters are missing something).
        A clean result is cached for `audit_days`, so repeat runs only pay for this once a week."""
        key = "audit:" + site.url
        if self.cache and self.audit_days and self.cache.get(key, self.audit_days * 86400):
            self.stats["audit_cached"] += 1
            return
        answers = await asyncio.gather(*(self._search(site, {}, term, 0, 20) for term in AUDIT_TERMS))
        for data, _ in answers:
            hits = [p for p in (data or {}).get("jobPostings") or []
                    if INDIA_LOCATION_RE.search((p.get("locationsText") or "") + " " + (p.get("externalPath") or ""))]
            if hits:
                self.stats["audit_hits"] += 1
                log(f"AUDIT-HIT {site.name} | {site.url} | {len(hits)} India-located job(s), e.g. "
                    f"{hits[0].get('title')} | {hits[0].get('locationsText')}")
                return  # not cached: reported again on the next run
        if self.cache and self.audit_days and all(data is not None for data, _ in answers):
            self.cache.put(key, {"audited": True})

    async def discover_sites(self, site: Site) -> tuple[list[Site], list[str]]:
        """The other career sites of the tenant of a failing site, from its robots.txt: (sites not in the list yet,
        ids of all other sites robots.txt names). The result is cached for ROBOTS_DAYS."""
        if site.shared:  # robots.txt of a shared host lists the sites of every tenant, not of this one
            return [], []
        key = "robots:" + site.base
        cached = self.cache.get(key, ROBOTS_DAYS * 86400) if self.cache else None
        if cached is not None:
            ids = cached["ids"]
        else:
            # plain-text headers: with the JSON ones of the API calls this URL can answer HTTP 406
            resp, why = await self._request("GET", f"{site.base}/robots.txt",
                                            headers={"Accept": "text/html,text/plain,*/*", "Content-Type": "text/plain"})
            if resp is None:
                log(f"  discovery: robots.txt of {site.base} not readable ({why})")
                return [], []
            ids = list(dict.fromkeys(SITEMAP_RE.findall(resp.text)))
            if self.cache:
                self.cache.put(key, {"ids": ids})
        base_key = f"{site.tenant}.{site.instance}/"
        others = [i for i in ids if i.lower() != site.site.lower()]
        new = [Site(site.name, f"{site.base}/{i}", site.tenant, site.instance, i) for i in others
               if base_key + i.lower() not in self.known]
        return new, others

    def _title_hits(self, title: str) -> set[str]:
        return {k for k, p in self.patterns.items() if p.search(title)}

    async def _enrich(self, site: Site, job: Job) -> str:
        """Fetch the posting detail into `job`. Returns "" on success, else the failure reason."""
        cached = self.cache.get(job.url) if self.cache else None
        if cached is not None and not cached.get("description"):
            cached = None  # an entry without description (older versions cached those) is fetched again
        if cached is not None:
            self.stats["cache_hits"] += 1
            job.location = cached["location"] or job.location
            if posted_date(job.posted) is None:  # the listing's date wins (see below)
                job.posted = cached["posted"] or job.posted
            job.req_id = cached["req_id"] or job.req_id
            job.description = cached["description"]
            return ""
        self.stats["req_detail"] += 1
        resp, reason = await self._request("GET", f"{site.api}{job.external_path}")
        if resp is None:
            return reason
        try:
            info = (resp.json() or {}).get("jobPostingInfo") or {}
        except ValueError:
            return "invalid JSON"
        locs = [v.strip() for v in [info.get("location"), *(info.get("additionalLocations") or [])]
                if isinstance(v, str) and v.strip()]
        if locs:
            job.location = " | ".join(dict.fromkeys(locs))
        # The listing's "Posted N Days Ago" is what Workday shows and it moves when a posting is renewed, while the
        # detail's startDate stays the first publication date (a posting renewed 6 days ago can say 22 days). The
        # listing's date therefore decides the --days filter; startDate is only used when the listing has none.
        if info.get("startDate") and posted_date(job.posted) is None:
            job.posted = str(info["startDate"])
        if info.get("jobReqId"):
            job.req_id = str(info["jobReqId"])
        if info.get("jobDescription"):
            job.description = html_to_text(info["jobDescription"])
        if self.cache and info and job.description:  # an empty description (a hiccup) must not be remembered for 14 days
            self.cache.put(job.url, {"location": " | ".join(dict.fromkeys(locs)), "posted": str(info.get("startDate") or ""),
                                     "req_id": str(info.get("jobReqId") or ""), "description": job.description})
        return ""

    async def scrape_site(self, site: Site) -> list[Job]:
        self.stats["sites"] += 1
        # A site with no India jobs can get its first one any day, so that outcome is remembered only for
        # --probe-days (12 hours by default: repeat runs on the same day skip it, a later run looks again).
        # A failed probe is never remembered: one hiccup would hide the whole site.
        use_cache = bool(self.cache and self.probe_days)
        none_key = "probe:" + site.url
        if use_cache and self.cache.get(none_key, self.probe_days * 86400):
            self.stats["probe_cached"] += 1
            self.stats["no_india"] += 1
            return []
        probe, reason = await self._search(site, {}, "", 0, 1)
        if probe is None:
            self.stats["dead"] += 1
            self.failed.append((site, reason))
            return []
        applied, india_count = india_filter(probe.get("facets") or [])
        if not applied:
            self.stats["no_india"] += 1
            if self.audit:
                await self._audit_no_india(site)
            if use_cache:
                self.cache.put(none_key, {"no_india": True})
            return []
        self.stats["with_india"] += 1

        # Small site: list all its India jobs with one paginated query (about N/20 requests) and match the
        # keywords on the titles here, instead of one search per keyword (24+ requests, each a chance of HTTP 429).
        # The keywords are then checked on the titles and, with --match description, on the descriptions of the
        # jobs posted within --days (one detail request each, cached), since Workday's own search is not used here.
        bulk = 0 < india_count <= self.fetch_all_max
        self.stats["bulk_sites"] += bulk
        found: dict[str, Job] = {}
        partial = ""  # first failure that may have hidden jobs of this site; the site is then retried
        idx, count = self.keyword_shard
        for label, kw in ([("", "")] if bulk else self.queries[idx::count]):
            postings, why = await self._search_all(site, applied, kw)
            partial = partial or why
            if postings is None:
                self.stats["errors"] += 1
                continue
            for p in postings:
                path = p.get("externalPath") or ""
                if not path:
                    continue
                job = found.get(path)
                if job is None:
                    bullets = p.get("bulletFields") or []
                    job = found[path] = Job(
                        company=site.name,
                        site=site.site,
                        title=p.get("title") or "",
                        location=p.get("locationsText") or "",
                        posted=p.get("postedOn") or "",
                        req_id=str(bullets[0]) if bullets else "",
                        url=f"{site.web}{path}",
                        time_type=p.get("timeType") or "",
                        remote_type=p.get("remoteType") or "",
                        external_path=path,
                    )
                job.keywords.add(label)

        # recency filter on the listing's relative date ("Posted 30+ Days Ago"), before any detail request
        found = {path: j for path, j in found.items() if not too_old(j.posted, self.max_days)}

        # keyword filter
        kept: list[Job] = []
        if self.match == "any" and not bulk:  # trust Workday's own full-text search
            kept = list(found.values())
            for job in kept:
                job.in_title = bool(self._title_hits(job.title))
        else:
            need_description: list[Job] = []
            for job in found.values():
                hits = self._title_hits(job.title)
                if hits:
                    job.keywords = hits
                    job.in_title = True
                    kept.append(job)
                elif self.match == "description":
                    need_description.append(job)
            if bulk and len(need_description) > len(self.queries):
                # Checking descriptions costs one detail request per job not seen before. When that is more than
                # the keyword searches would cost, let Workday's full-text search name the candidates instead.
                free = {j.url for j in need_description if self.cache and (self.cache.get(j.url) or {}).get("description")}  # cached: no request
                if len(need_description) - len(free) > len(self.queries):
                    candidates, ok = await self._keyword_paths(site, applied)
                    if ok:
                        self.stats["bulk_searched"] += 1
                        need_description = [j for j in need_description
                                            if j.external_path in candidates or j.url in free]
            if need_description:
                whys = await asyncio.gather(*(self._enrich(site, j) for j in need_description))
                partial = partial or next((w for w in whys if w), "")
                for job in need_description:
                    hits = {k for k, p in self.patterns.items() if p.search(job.description)}
                    if hits:
                        job.keywords = hits
                        kept.append(job)

        if self.details and kept:
            await asyncio.gather(*(self._enrich(site, j) for j in kept if not j.description))
        kept = [j for j in kept if not too_old(j.posted, self.max_days)]
        for j in kept:  # one format for the report: 'Posted 6 Days Ago' -> the date
            d = posted_date(j.posted)
            if d:
                j.posted = d.isoformat()
        if partial:  # keep what was found, but list the site as failed so it is retried / reported
            self.failed.append((site, f"{PARTIAL}{partial}"))
        self.stats["jobs"] += len(kept)
        return kept


def parse_shard(value: str) -> tuple[int, int]:
    """'I/N' -> (I, N) with 0 <= I < N."""
    try:
        idx, count = (int(x) for x in value.split("/"))
    except ValueError:
        sys.exit(f"--shard must look like I/N (e.g. 0/16), got {value!r}")
    if count < 1 or not 0 <= idx < count:
        sys.exit(f"--shard {value}: I must be at least 0 and below N")
    return idx, count


def rescuable(reason: str) -> bool:
    """A failure another runner (another IP address) may not have: temporary errors, the time budget, and the
    "permanent" HTTP 401/403/404/422 (an IP address can be refused or served an error that another one is not)."""
    return retryable(reason) or BUDGET_REASON in reason or reason.removeprefix(PARTIAL) in PERMANENT_FAILURES


def named(site: Site, names: str) -> bool:
    """True when the name or tenant of `site` contains one of the comma separated `names`."""
    needles = [c.strip().lower() for c in names.split(",") if c.strip()]
    return any(n in site.name.lower() or n in site.tenant.lower() for n in needles)


def pick_shard(sites: list[Site], value: str) -> list[Site]:
    """The sites of shard I/N (every N-th); all of them when `value` is empty."""
    if not value:
        return sites
    idx, count = parse_shard(value)
    return sites[idx::count]


def rescue_sites(folder: str, only: str = "*.json") -> list[Site]:
    """The sites that failed for a reason another runner may not have, in the shard files of `folder` (`only`: a
    glob for some of the files, e.g. the one of a heavy runner)."""
    found: dict[str, Site] = {}
    for f in sorted(Path(folder).expanduser().glob(only)):
        for n, u, t, i, s, why in json.loads(f.read_text(encoding="utf-8"))["failed"]:
            if rescuable(why):
                found[u] = Site(n, u, t, i, s)
    return [found[u] for u in sorted(found)]


def retryable(reason: str) -> bool:
    """True for failures worth another attempt: rate limit, server errors, timeouts / connection errors."""
    r = reason.removeprefix(PARTIAL)
    return r.startswith(("HTTP 429", "HTTP 5")) or r.endswith(("Timeout", "Error")) and not r.startswith("HTTP")


def sites_to_scan(args: argparse.Namespace, listed: list[Site]) -> list[Site]:
    """The sites this runner scans: its shard of the list, or of what a rescue takes over from the shard files.

    --heavy NAMES: the normal runners leave those sites out (after the split, so the split of the others does not
    move and their caches stay valid). With --keyword-shard I/N a runner scans nothing else; its rescue
    (--rescue DIR) takes over only what heavy runner I reported as failed."""
    rescue, heavy, kw_shard = getattr(args, "rescue", ""), getattr(args, "heavy", ""), getattr(args, "keyword_shard", "")
    if rescue:
        sites = rescue_sites(rescue, f"heavy-{parse_shard(kw_shard)[0]}.json" if heavy and kw_shard else "*.json")
    else:
        sites = listed
    if args.company:
        sites = [s for s in sites if named(s, args.company)]
    if args.max_sites:
        sites = sites[: args.max_sites]
    if heavy and kw_shard and not rescue:   # a heavy runner: only those sites
        sites = [s for s in sites if named(s, heavy)]
    sites = pick_shard(sites, args.shard)  # every N-th site, so parallel runners (each with its own IP) split the list
    if heavy and not kw_shard:   # a normal runner leaves the heavy sites to the heavy runners
        sites = [s for s in sites if not named(s, heavy)]
    return sites


async def run(args: argparse.Namespace) -> tuple[list[Job], list[tuple[Site, str]]]:
    keywords = [k.strip() for k in args.keywords.split(",") if k.strip()]
    if not keywords:
        sys.exit("no keywords given")

    listed = load_sites(args.csv or str(ensure_local_csv(args.refresh_csv)))  # the whole list, also for a shard
    sites = sites_to_scan(args, listed)
    log(f"{len(sites)} Workday sites | keywords={keywords} | match={args.match} | last {args.days or 'all'} days")

    kw_shard = getattr(args, "keyword_shard", "")
    cache = None if args.no_cache else DetailCache(CACHE_PATH, ttl_days=args.cache_days)
    scraper = Scraper(keywords, args.match, args.concurrency, args.timeout, not args.no_details, args.days,
                      rate=args.rate, cache=cache, fetch_all_max=args.fetch_all_max, probe_days=args.probe_days,
                      audit=args.audit, audit_days=getattr(args, "audit_days", AUDIT_DAYS),
                      keyword_shard=parse_shard(kw_shard) if kw_shard else (0, 1))
    results: list[Job] = []
    started = time.monotonic()
    budget = getattr(args, "max_minutes", 0) * 60  # 0 = no limit
    out_of_time = lambda: bool(budget) and time.monotonic() - started > budget  # noqa: E731
    if budget:  # also stops the requests of the sites in progress, see Scraper._request
        scraper.deadline = asyncio.get_running_loop().time() + budget
    scraper.known = {f"{s.tenant}.{s.instance}/{s.site}".lower() for s in listed}

    async def process(batch: list[Site], label: str = "") -> None:
        """Scrape `batch` with args.workers parallel workers, collecting jobs into `results`."""
        done = 0
        queue: asyncio.Queue[Site] = asyncio.Queue()
        for s in batch:
            queue.put_nowait(s)

        async def worker() -> None:
            nonlocal done
            while True:
                try:
                    site = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                if out_of_time():  # a throttled runner: stop, and report the rest as failed instead of hanging
                    scraper.failed.append((site, f"{BUDGET_REASON} ({args.max_minutes:g} min), not scanned"))
                    done += 1
                    continue
                try:
                    jobs = await scraper.scrape_site(site)
                except Exception as exc:  # one broken tenant must not stop the run
                    scraper.stats["errors"] += 1
                    log(f"  ! {site.url}: {exc!r}")
                    jobs = []
                for j in jobs:
                    results.append(j)
                    log(f"  + {j.company} | {j.title} | {j.location}")
                done += 1
                if done % 100 == 0 or done == len(batch):
                    st = scraper.stats
                    log(f"{label}[{done}/{len(batch)}] {time.monotonic() - started:.0f}s  "
                        f"india_sites={st['with_india']} failed={len(scraper.failed)} matches={st['jobs']}")

        await asyncio.gather(*(worker() for _ in range(args.workers)))

    async def discover() -> None:
        """Sites that answered 403 / 404 may have been renamed or be private while the tenant has other public career
        sites: scan the ones its robots.txt names and that are not in the list. The failure of such a site is dropped
        (the tenant is covered by those sites); a site of this kind that fails the same way is not reported either."""
        origins = [(s, r) for s, r in scraper.failed if r in DISCOVER_FAILURES]
        if not origins or out_of_time():
            return
        found = await asyncio.gather(*(scraper.discover_sites(s) for s, _ in origins))
        failing = {f"{s.tenant}.{s.instance}/{s.site}".lower() for s, _ in origins}
        # covered: robots.txt names a site of the tenant that is not itself one of the failing sites
        covered = {s.url for (s, _), (_, others) in zip(origins, found)
                   if any(f"{s.tenant}.{s.instance}/{i}".lower() not in failing for i in others)}
        new: dict[str, Site] = {}
        for new_sites, _ in found:
            for s in new_sites:
                new.setdefault(f"{s.tenant}.{s.instance}/{s.site}".lower(), s)
        log(f"discovery: {len(origins)} sites failed with 403/404; robots.txt names other career sites for "
            f"{len(covered)} of them, {len(new)} of those are not in the list: scanning them")
        scraper.failed = [(s, r) for s, r in scraper.failed if s.url not in covered]
        before = len(scraper.failed)
        await process(list(new.values()), "discovered ")
        # a site that robots.txt names but that is private (403 / 404 again) is expected, not a failure to report
        scraper.failed = scraper.failed[:before] + [(s, r) for s, r in scraper.failed[before:] if r not in DISCOVER_FAILURES]
        scraper.stats["discovered"] = len(new)

    try:
        await process(sites)
        if getattr(args, "discover", False):
            await discover()
        for n in range(1, args.retry_passes + 1):
            retry = [(s, r) for s, r in scraper.failed if retryable(r)]
            if not retry or out_of_time():
                break
            log(f"retry pass {n}/{args.retry_passes}: {len(retry)} site(s) failed with a temporary error "
                f"(rate limit / timeout); trying them again in {args.retry_wait}s")
            await asyncio.sleep(args.retry_wait)
            scraper.failed = [(s, r) for s, r in scraper.failed if not retryable(r)]
            scraper.stats["sites"] -= len(retry)
            scraper.stats["dead"] -= sum(not r.startswith(PARTIAL) for _, r in retry)
            await process([s for s, _ in retry], f"retry {n} ")
    finally:
        await scraper.close()
        if cache:
            cache.close()
    st = scraper.stats
    log(f"{st['bulk_sites']} of {st['with_india']} India sites listed in full ({st['bulk_searched']} of them also "
        f"searched per keyword to find description matches cheaply), the rest searched per keyword; "
        f"{st['probe_cached']} sites skipped from the probe cache")
    if args.audit:
        log(f"audit of the {st['no_india']} sites without India jobs: {st['audit_cached']} already audited within "
            f"{scraper.audit_days:g} days, {st['audit_hits']} AUDIT-HIT (a site whose text search finds India-located jobs)")
    if st["discovered"]:
        log(f"{st['discovered']} career sites found through robots.txt were scanned")
    log(f"requests: {st['req_probe']} probes, {st['req_search']} searches, {st['req_detail']} job details "
        f"({st['cache_hits']} more from cache), {st['http_429']} HTTP 429 | {time.monotonic() - started:.0f}s")

    # the same posting is often listed on several sites of one tenant: keep one copy
    unique: dict[tuple[str, str], Job] = {}
    for j in results:
        key = (urlsplit(j.url).hostname or "", j.external_path)
        if key in unique:
            unique[key].keywords |= j.keywords
        else:
            unique[key] = j
    return sorted(unique.values(), key=lambda j: (j.company.lower(), j.title.lower())), scraper.failed


CITY_ALIASES = {"bengaluru": "Bangalore", "bangaluru": "Bangalore", "bengalooru": "Bangalore",
                "banglore": "Bangalore", "gurugram": "Gurgaon", "grugram": "Gurgaon", "gurgoan": "Gurgaon", "cochin": "Kochi", "calcutta": "Kolkata",
                "mysuru": "Mysore", "mangaluru": "Mangalore", "trivandrum": "Thiruvananthapuram",
                "bhubaneshwar": "Bhubaneswar", "vizag": "Visakhapatnam", "puducherry": "Pondicherry"}
CITY_RE = re.compile(
    r"(?<![A-Za-z])(" + "|".join(re.escape(c) for c in sorted(INDIA_CITIES, key=len, reverse=True) if c != "India")
    + r")(?![A-Za-z])", re.IGNORECASE)


def cities_of(location: str) -> list[str]:
    """Canonical Indian city names mentioned in a location string (for the city filter)."""
    found = []
    for m in CITY_RE.finditer(location):
        name = CITY_ALIASES.get(m.group(1).lower(), m.group(1).title())
        if name not in found:
            found.append(name)
    return found


HTML_TEMPLATE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Workday India jobs</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#f4f6fb;color:#172033;font:14px/1.5 system-ui,Segoe UI,Arial}
header{background:linear-gradient(120deg,#13213d,#2457d6);color:#fff;padding:24px clamp(16px,4vw,46px)}
h1{margin:0 0 4px;font-size:clamp(22px,3vw,32px)}header p{margin:2px 0;color:#dce6ff}
main{padding:18px clamp(12px,3vw,38px) 48px}
.toolbar,.tablewrap{background:#fff;border:1px solid #e2e7f0;border-radius:11px}
.toolbar{padding:12px;display:flex;flex-wrap:wrap;gap:9px;margin-bottom:10px;align-items:center}
input[type=search],select{font:inherit;border:1px solid #cbd3df;border-radius:8px;padding:9px;min-width:170px;background:#fff}
input[type=search]{flex:1;min-width:240px}
.chips{display:flex;flex-wrap:wrap;gap:6px;align-items:center}
.chip{border:1px solid #cbd3df;border-radius:99px;padding:4px 11px;cursor:pointer;user-select:none;background:#fff}
.chip.on{background:#2457d6;border-color:#2457d6;color:#fff}
button{border:0;border-radius:8px;background:#647084;color:#fff;padding:9px 14px;font:inherit;cursor:pointer}
#count{margin:6px 2px 10px;color:#48546a}
.tablewrap{overflow:auto}table{border-collapse:collapse;width:100%;min-width:950px}
th,td{padding:9px 12px;border-bottom:1px solid #e7eaf0;text-align:left;vertical-align:top;max-width:420px}
th{position:sticky;top:0;background:#eef2f8;white-space:nowrap;cursor:pointer}th.s-asc:after{content:" \\25B2"}th.s-desc:after{content:" \\25BC"}
tr:hover td{background:#f8faff}a{color:#2457d6;font-weight:650;text-decoration:none}a:hover{text-decoration:underline}
.kw{display:inline-block;background:#e8efff;color:#2457d6;border-radius:5px;padding:0 6px;margin:0 3px 2px 0;font-size:12px}
.banner{background:#fff8c5;border:1px solid #d4a72c;border-radius:6px;padding:10px 14px;margin-bottom:12px}
.banner p{margin:4px 0}.banner ul{margin:4px 0 8px;padding-left:20px}.banner summary{cursor:pointer;font-weight:650}
.banner a{font-weight:400}
</style></head><body>
<header><h1>Workday India jobs</h1><p>Generated __GENERATED__ &middot; search keywords: __KEYWORDS__</p></header>
<main>
<div id="failed" class="banner" hidden></div>
<div class="toolbar">
 <input type="search" id="q" placeholder="Filter by title, company, location, req id (space = AND)">
 <select id="company"><option value="">All companies</option></select>
 <select id="city"><option value="">All cities</option></select>
 <select id="type"><option value="">Any time type</option></select>
 <select id="mode"><option value="">Any work mode</option><option value="remote">Remote / WFH</option>
  <option value="hybrid">Hybrid</option><option value="onsite">On-site / not stated</option></select>
 <select id="age"><option value="">At any time</option><option value="0">Today</option><option value="1">Last 1 day</option>
  <option value="2">Last 2 days</option><option value="3">Last 3 days</option><option value="7">Last 7 days</option>
  <option value="15">Last 15 days</option></select>
 <div class="chips" id="kwchips"></div>
 <label class="chip" style="display:inline-flex;gap:6px"><input type="checkbox" id="intitle"> keyword in title only</label>
 <button id="reset">Reset</button>
</div>
<div id="count"></div>
<div class="tablewrap"><table><thead><tr id="head"></tr></thead><tbody id="rows"></tbody></table></div>
</main>
<script>
const JOBS = __DATA__;
const FAILED = __FAILED__;
const COLS = [["company","Company"],["title","Title"],["location","Location"],["date","Posted"],["keywords","Keywords"],["time_type","Type"],["work_mode","Mode"],["req_id","Req id"]];
const $ = id => document.getElementById(id);
const esc = t => String(t ?? "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
let sortKey = "company", sortDir = 1, activeKw = new Set();
const uniq = f => [...new Set(JOBS.flatMap(f).filter(Boolean))].sort((a,b)=>a.localeCompare(b));
function fill(id, vals){ $(id).insertAdjacentHTML("beforeend", vals.map(v=>`<option>${esc(v)}</option>`).join("")); }
fill("company", uniq(j=>[j.company])); fill("city", uniq(j=>j.cities)); fill("type", uniq(j=>[j.time_type]));
const allKw = uniq(j=>j.keywords);
$("kwchips").innerHTML = allKw.map(k=>`<span class="chip" data-k="${esc(k)}">${esc(k)}</span>`).join("");
$("kwchips").onclick = e => { const k = e.target.dataset.k; if(!k) return;
  activeKw.has(k) ? activeKw.delete(k) : activeKw.add(k); e.target.classList.toggle("on"); render(); };
$("head").innerHTML = COLS.map(([k,l])=>`<th data-k="${k}">${l}</th>`).join("");
$("head").onclick = e => { const k = e.target.dataset.k; if(!k) return;
  sortDir = sortKey===k ? -sortDir : 1; sortKey = k; render(); };
["q","company","city","type","mode","age","intitle"].forEach(id => $(id).addEventListener(id==="q"?"input":"change", render));
$("reset").onclick = () => { $("q").value=""; ["company","city","type","mode","age"].forEach(i=>$(i).value="");
  $("intitle").checked=false; activeKw.clear(); document.querySelectorAll(".chip.on").forEach(c=>c.classList.remove("on")); render(); };
function render(){
  const terms = $("q").value.toLowerCase().split(/\\s+/).filter(Boolean);
  const co=$("company").value, ci=$("city").value, ty=$("type").value, mo=$("mode").value, ag=$("age").value;
  const rows = JOBS.filter(j =>
    (!co || j.company===co) && (!ci || j.cities.includes(ci)) && (!ty || j.time_type===ty) && (!mo || (mo==="onsite" ? !j.work_mode : j.work_mode===mo)) && (!$("intitle").checked || j.in_title) && (ag==="" || (j._age!==null && j._age<=+ag)) &&
    (!activeKw.size || j.keywords.some(k=>activeKw.has(k))) &&
    terms.every(t => j._h.includes(t)));
  const val = j => Array.isArray(j[sortKey]) ? j[sortKey].join(",") : String(j[sortKey] ?? "");
  rows.sort((a,b)=>val(a).localeCompare(val(b), undefined, {numeric:true, sensitivity:"base"})*sortDir);
  $("rows").innerHTML = rows.map(j=>`<tr><td>${esc(j.company)}</td><td><a href="${esc(j.url)}" target="_blank" rel="noopener">${esc(j.title)}</a></td>`+
    `<td>${esc(j.location)}</td><td>${esc(j.date)}${j._age===null?"":` <span style="color:#647084">(${j._age===0?"today":j._age+"d ago"})</span>`}</td><td>${j.keywords.map(k=>`<span class="kw">${esc(k)}</span>`).join("")}</td>`+
    `<td>${esc(j.time_type)}</td><td>${j.work_mode?`<span class="kw">${j.work_mode==="remote"?"Remote / WFH":"Hybrid"}</span>`:""}</td><td>${esc(j.req_id)}</td></tr>`).join("");
  $("count").textContent = `${rows.length} of ${JOBS.length} jobs`;
  document.querySelectorAll("#head th").forEach(th => th.className = th.dataset.k===sortKey ? (sortDir>0?"s-asc":"s-desc") : "");
}
const today = new Date(); today.setHours(0,0,0,0);
JOBS.forEach(j => j._age = j.date ? Math.max(0, Math.round((today - new Date(j.date+"T00:00:00"))/864e5)) : null);
JOBS.forEach(j => j._h = [j.company,j.title,j.location,j.req_id,j.keywords.join(" ")].join(" ").toLowerCase());
function el(tag, text, parent){ const e = document.createElement(tag); if(text) e.textContent = text; if(parent) parent.append(e); return e; }
function siteLink(f, parent){ const a = el("a", f.name, parent);
  if(/^https:[/][/]/.test(f.url)){ a.href = f.url; a.target = "_blank"; a.rel = "noopener noreferrer"; } return a; }
if(FAILED.length){
  const box = $("failed"), temp = FAILED.filter(f => !f.permanent), perm = FAILED.filter(f => f.permanent);
  box.hidden = false;
  if(temp.length){
    el("p", `${temp.length} site(s) could not be fully scanned in this run (temporary error), so some of their jobs are missing. Run again later:`, box);
    const ul = el("ul", "", box);
    temp.forEach(f => { const li = el("li", "", ul); siteLink(f, li); li.append(` - ${f.reason}`); });
  }
  if(perm.length){
    const codes = [...new Set(perm.map(f => f.reason.replace(/^partial: /, "")))].sort();
    const d = el("details", "", box);
    el("summary", `${perm.length} site(s) cannot be scanned, Workday itself answers with an error (retrying does not help): ` +
      codes.map(c => `${c} x${perm.filter(f => f.reason.replace(/^partial: /, "") === c).length}`).join(", ") + " - click for the sites", d);
    codes.forEach(c => { const group = perm.filter(f => f.reason.replace(/^partial: /, "") === c);
      const p = el("p", "", d); el("b", c, p); p.append(` - ${group[0].meaning} (${group.length}): `);
      group.forEach((f, i) => { if(i) p.append(", "); siteLink(f, p); }); });
  }
}
render();
</script></body></html>
"""


PERMANENT_MEANING = {  # what Workday means by the answers a rescue cannot change
    "HTTP 401": "Workday cannot verify the credentials of the career site (private or misconfigured site)",
    "HTTP 403": "permission denied: the career site is not public",
    "HTTP 404": "career site not found",
    "HTTP 422": "career site deactivated or does not exist",
}


def failed_rows(failed: list[tuple[Site, str]]) -> list[dict]:
    """The sites the report could not scan, one row per site, for the banner: `permanent` = Workday itself answers
    with an error (HTTP 401/403/404/422), anything else (rate limit, time budget, 5xx, a runner that crashed) is
    temporary and means jobs are missing from this run."""
    rows: dict[str, dict] = {}
    for site, why in failed:
        code = why.removeprefix(PARTIAL)
        rows[site.url] = {"name": site.name, "url": site.url, "reason": why, "permanent": code in PERMANENT_FAILURES,
                          "meaning": PERMANENT_MEANING.get(code, "")}
    return sorted(rows.values(), key=lambda r: (r["name"].lower(), r["url"]))


# Work mode, same rules as jobs_engine.work_mode (the scrape.yml report): the title, location and Workday's own
# remoteType are trusted ("Remote - India"); the description only counts for explicit phrases, because "remote
# servers" or "remote teams" would otherwise flag ordinary on-site jobs.
REMOTE_HEAD_RE = re.compile(r"\bremote(ly)?\b|work(ing)? from home|\bwfh\b|home[- ]?based|telecommut", re.I)
REMOTE_TEXT_RE = re.compile(r"\bfully remote\b|\bremote[- ](first|role|position|job|opportunity|work)\b|"
                            r"\b(this|is a|position is|role is) remote\b|\bremote within\b|telecommut", re.I)
REMOTE_WEAK_RE = re.compile(r"work(ing)? from home|\bwfh\b", re.I)
HYBRID_RE = re.compile(r"\bhybrid\b|\bflex(ible)?\b", re.I)
PARTIAL_OFFICE_RE = re.compile(
    r"\b(?:in|at) the office\b.{0,40}\bdays?\b|\bdays?\b.{0,40}\b(?:in|at) the office\b|"
    r"\bdays? (?:a|per|each) week\b.{0,40}\b(?:home|office|on-?site)\b|"
    r"\b(?:home|office|on-?site)\b.{0,40}\bdays? (?:a|per|each) week\b", re.I)


def work_mode(job: dict) -> str:
    """'remote', 'hybrid' or '' (on-site / not stated), from the job's title, location, remoteType and description."""
    head = f"{job.get('title', '')} {job.get('location', '')} {job.get('remote_type', '')}"
    text = job.get("description", "") or ""
    if REMOTE_HEAD_RE.search(head) or REMOTE_TEXT_RE.search(text):
        return "remote"
    hybrid = HYBRID_RE.search(job.get("remote_type", "") or "") or re.search(r"\bhybrid\b", head, re.I) \
        or re.search(r"\bhybrid\b", text, re.I) or PARTIAL_OFFICE_RE.search(text)
    if REMOTE_WEAK_RE.search(text) and not hybrid:
        return "remote"
    return "hybrid" if hybrid else ""


def render_html(jobs: list[dict], keywords: list[str], failed: list[tuple[Site, str]] | None = None) -> str:
    """Self-contained HTML page (data embedded) with text, company, city, type and keyword filters, and a banner
    with the sites that could not be scanned."""
    rows = [{**{c: j.get(c, "") for c in ("company", "title", "location", "posted", "req_id", "time_type", "url")},
             "in_title": bool(j.get("in_title")),
             "work_mode": work_mode(j),
             "keywords": sorted(j.get("keywords") or []),
             "cities": cities_of(j.get("location", "")),
             "date": str(posted_date(j.get("posted", "")) or "")} for j in jobs]
    data = json.dumps(rows, ensure_ascii=False).replace("</", "<\\/")
    failed_data = json.dumps(failed_rows(failed or []), ensure_ascii=False).replace("</", "<\\/")
    return (HTML_TEMPLATE.replace("__DATA__", data).replace("__FAILED__", failed_data)
            .replace("__GENERATED__", datetime.now().strftime("%Y-%m-%d %H:%M"))
            .replace("__KEYWORDS__", html.escape(", ".join(keywords))))


def job_rows(jobs: list[Job]) -> list[dict]:
    return [{**{c: getattr(j, c) for c in ("company", "site", "title", "location", "posted", "req_id",
                                            "time_type", "remote_type", "url", "description", "in_title")},
             "keywords": sorted(j.keywords)} for j in jobs]


def dump_shard(jobs: list[Job], failed: list[tuple[Site, str]], path: str, rescued: list[str] | None = None) -> None:
    """Shard result for --merge-jobs: the jobs plus the sites that failed. `rescued` (a --rescue run): the sites it
    took over from the other shards, whose earlier failure is replaced by this file's result."""
    out = Path(path).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    data = {"jobs": job_rows(jobs), "failed": [[s.name, s.url, s.tenant, s.instance, s.site, r] for s, r in failed]}
    if rescued is not None:
        data["rescued"] = rescued
    out.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    log(f"{len(jobs)} jobs, {len(failed)} failed sites -> {out}")


SHARD_LOST = "shard did not finish (its runner failed)"  # failure reason of the sites of a missing shard file


def load_shards(folder: str, expect: int = 0, listed: list[Site] | None = None, expect_heavy: int = 0,
                heavy: str = "") -> tuple[list[Job], list[tuple[Site, str]]]:
    """Read what dump_shard wrote; a posting found by two shards (same tenant) is merged.

    With `expect` = N (the number of shards of the scrape), a missing `I.json` (its runner crashed or timed out) does
    not stop the report: the sites of that shard are listed as failed, so they show up as not scanned. The same for
    the `expect_heavy` runners of the heavy sites (`heavy-I.json`): their sites are only partly scanned without one."""
    files = sorted(Path(folder).expanduser().glob("*.json"))
    if not files and not expect:
        sys.exit(f"no shard files (*.json) in {folder}")
    unique: dict[str, Job] = {}
    failed: list[tuple[Site, str]] = []
    first_failures: list[tuple[Site, str]] = []   # from the normal shards
    rescued: set[str] = set()                     # sites a rescue run scanned again
    for f in files:
        data = json.loads(f.read_text(encoding="utf-8"))
        for r in data["jobs"]:
            job = Job(**{**r, "keywords": set(r.get("keywords") or [])})
            if job.url in unique:
                unique[job.url].keywords |= job.keywords
            else:
                unique[job.url] = job
        rows = [(Site(n, u, t, i, s), why) for n, u, t, i, s, why in data["failed"]]
        if "rescued" in data:
            rescued.update(data["rescued"])
            failed.extend(rows)
        else:
            first_failures.extend(rows)
    # a failure that a rescue run has taken over is replaced by that run's own result
    failed.extend((s, why) for s, why in first_failures if not (rescuable(why) and s.url in rescued))
    log(f"merged {len(files)} shard file(s), {len(rescued)} site(s) were scanned again by a rescue run")
    for i in range(expect):
        if not (Path(folder).expanduser() / f"{i}.json").exists():
            lost = pick_shard(listed or [], f"{i}/{expect}")
            log(f"WARNING: shard {i}/{expect} has no result file; its {len(lost)} sites are listed as not scanned")
            failed.extend((site, SHARD_LOST) for site in lost)
    missing = [i for i in range(expect_heavy) if not (Path(folder).expanduser() / f"heavy-{i}.json").exists()]
    if missing:
        sites = [s for s in listed or [] if named(s, heavy)]
        log(f"WARNING: heavy runner(s) {missing} of {expect_heavy} have no result file; "
            f"{len(sites)} site(s) are only partly scanned")
        failed.extend((site, SHARD_LOST) for site in sites)
    return sorted(unique.values(), key=lambda j: (j.company.lower(), j.title.lower())), failed


def write_outputs(jobs: list[Job], failed: list[tuple[Site, str]], out: str, keywords: list[str]) -> Path:
    now = datetime.now()
    stamp = now.strftime("%Y%m%d_%H%M%S")
    base = Path(out).expanduser() / now.strftime("%Y-%m-%d")  # one folder per day: output/2026-11-16/
    base.mkdir(parents=True, exist_ok=True)
    csv_path = base / f"workday_india_jobs_{stamp}.csv"
    json_path = base / f"workday_india_jobs_{stamp}.json"
    cols = ["company", "title", "location", "posted", "keywords", "req_id", "time_type", "remote_type", "url"]
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(cols)
        for j in jobs:
            w.writerow([j.company, j.title, j.location, j.posted, ",".join(sorted(j.keywords)),
                        j.req_id, j.time_type, j.remote_type, j.url])
    rows = job_rows(jobs)
    with json_path.open("w", encoding="utf-8") as fh:
        json.dump(rows, fh, indent=2, ensure_ascii=False)
    html_path = base / f"workday_india_jobs_{stamp}.html"
    html_path.write_text(render_html(rows, keywords, failed), encoding="utf-8")
    failed_path = base / f"workday_failed_sites_{stamp}.csv"
    with failed_path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["name", "url", "reason"])
        w.writerows((s.name, s.url, r) for s, r in failed)
    log(f"\n{len(jobs)} jobs for keywords {keywords}\n  {html_path}\n  {csv_path}\n  {json_path}"
        f"\n  {failed_path} ({len(failed)} sites unreachable: retired site or Workday maintenance - rerun later)")
    return html_path


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-k", "--keywords", default=DEFAULT_KEYWORDS,
                    help=f"comma separated keywords (default: {DEFAULT_KEYWORDS})")
    ap.add_argument("-m", "--match", choices=["title", "description", "any"], default="description",
                    help="title: keyword must be a whole word in the job title; "
                         "description: title OR job description (default; extra request per non-title hit); "
                         "any: keep everything Workday's own search returns (noisy)")
    ap.add_argument("--csv", help="Workday sites CSV: URL or local path (default: workday.csv next to this "
                                  "script, downloaded on first use)")
    ap.add_argument("--refresh-csv", action="store_true", help="download workday.csv again before running")
    ap.add_argument("-o", "--out", default="output", help="output directory (default: ./output)")
    ap.add_argument("--company", help="only sites whose name/tenant contains one of these (comma separated)")
    ap.add_argument("--max-sites", type=int, help="only process the first N sites (for testing)")
    ap.add_argument("--shard", default="", metavar="I/N",
                    help="scan only every N-th site, starting at I (0-based), e.g. 3/16; use with --dump-jobs")
    ap.add_argument("--dump-jobs", default="", metavar="FILE",
                    help="write the jobs and failed sites to this JSON file instead of the report files "
                         "(for a shard; combine the files with --merge-jobs)")
    ap.add_argument("--merge-jobs", default="", metavar="DIR",
                    help="do not scrape: read the *.json files that --dump-jobs wrote into DIR and build the report")
    ap.add_argument("--expect-shards", type=int, default=0, metavar="N",
                    help="with --merge-jobs: the scrape had N shards; a shard without a result file (runner crashed) "
                         "is reported as not scanned instead of being ignored")
    ap.add_argument("--workers", type=int, default=25, help="sites processed in parallel (default 25)")
    ap.add_argument("--concurrency", type=int, default=25, help="max in-flight HTTP requests (default 25)")
    ap.add_argument("--timeout", type=float, default=30.0, help="HTTP timeout seconds (default 30)")
    ap.add_argument("--rate", type=float, default=6.0,
                    help="max requests started per second across all sites (default 6, 0 = unlimited). "
                         "Workday rate-limits per IP: too fast and most sites answer HTTP 429; the script "
                         "slows itself down on a 429, so this is a ceiling")
    ap.add_argument("--fetch-all-max", type=int, default=400, metavar="N",
                    help="a site with at most N India jobs is listed once and the keywords are matched here (titles, "
                         "and descriptions with --match description) instead of one Workday search per keyword; "
                         "bigger sites are searched per keyword (default 400, 0 = always search)")
    ap.add_argument("--no-audit", dest="audit", action="store_false",
                    help="skip the audit. By default every site judged to have no India jobs is double-checked with "
                         "plain text searches (India, Bangalore, Hyderabad) and AUDIT-HIT is logged for any that "
                         "return an India-located job")
    ap.add_argument("--audit-days", type=float, default=AUDIT_DAYS, metavar="N",
                    help=f"audit a site at most once in N days (default {AUDIT_DAYS}; 0 = every time it is probed)")
    ap.add_argument("--probe-days", type=float, default=0.5, metavar="N",
                    help="do not probe again a site that had no India jobs for N days (default 0.5 = 12 hours: a run "
                         "on a later day probes every site again, so a new India job is never hidden; 0 = always "
                         "probe). A site that fails is probed again on every run")
    ap.add_argument("--no-cache", action="store_true",
                    help="do not read or write the posting-detail cache (~/.cache/mncs-jobs-scraper/workday-details.sqlite)")
    ap.add_argument("--cache-days", type=int, default=14,
                    help="reuse cached posting details up to N days old (default 14)")
    ap.add_argument("--no-discover", dest="discover", action="store_false",
                    help="do not look for other career sites of a tenant whose listed site answers 403 / 404 "
                         "(by default its robots.txt is read and the sites it names are scanned)")
    ap.add_argument("--heavy", default="", metavar="NAMES",
                    help="sites (name or tenant contains one of these, comma separated) so large that one runner "
                         "cannot scan them in time. Without --keyword-shard they are skipped; with it, only they "
                         "are scanned, and only with every N-th keyword; the runners' files are merged as usual")
    ap.add_argument("--keyword-shard", default="", metavar="I/N",
                    help="with --heavy: search only every N-th keyword, starting at I (0-based)")
    ap.add_argument("--expect-heavy", type=int, default=0, metavar="N",
                    help="with --merge-jobs and --heavy: N heavy runners ran (heavy-I.json); a missing file is "
                         "reported as the heavy sites only partly scanned")
    ap.add_argument("--rescue", default="", metavar="DIR",
                    help="scan only the sites that failed with a temporary error or the time budget in the shard files "
                         "of DIR (use with --shard I/N so several runners, each with a new IP address, share them)")
    ap.add_argument("--count-rescue", action="store_true",
                    help="with --rescue DIR: only print how many sites this rescue would scan, and stop "
                         "(the workflow sizes the number of rescue runners from it)")
    ap.add_argument("--max-minutes", type=float, default=0, metavar="N",
                    help="stop starting new sites after N minutes (a throttled runner); the sites not scanned are "
                         "listed as failed in the report. Default 0 = no limit")
    ap.add_argument("--retry-passes", type=int, default=2,
                    help="how many times to retry sites that failed with a temporary error (default 2, 0 = off)")
    ap.add_argument("--retry-wait", type=int, default=60, help="seconds to wait before a retry pass (default 60)")
    ap.add_argument("--no-details", action="store_true",
                    help="skip the per-job detail request (location may stay as '2 Locations', no description)")
    ap.add_argument("-d", "--days", type=int, default=15,
                    help="only jobs posted in the last N days (default 15, 0 = no limit)")
    ap.add_argument("--open", action="store_true", help="open the HTML page in the browser when done")
    ap.add_argument("--from-json", metavar="FILE",
                    help="skip scraping: rebuild the HTML page from an earlier workday_india_jobs_*.json")
    args = ap.parse_args()

    if args.from_json:
        rows = json.loads(Path(args.from_json).expanduser().read_text(encoding="utf-8"))
        rows = [r for r in rows if not too_old(r.get("posted", ""), args.days)]
        kws = sorted({k for r in rows for k in r.get("keywords", [])})
        out = Path(args.from_json).expanduser().with_suffix(".html")
        out.write_text(render_html(rows, kws), encoding="utf-8")
        log(f"{len(rows)} jobs -> {out}")
        if args.open:
            webbrowser.open(out.resolve().as_uri())
        return

    if args.merge_jobs:
        listed = (load_sites(args.csv or str(ensure_local_csv(args.refresh_csv)))
                  if args.expect_shards or args.expect_heavy else None)
        jobs, failed = load_shards(args.merge_jobs, args.expect_shards, listed, args.expect_heavy, args.heavy)
    else:
        rescued = None
        if args.count_rescue:
            if not args.rescue:
                ap.error("--count-rescue needs --rescue")
            print(len(sites_to_scan(args, load_sites(args.csv or str(ensure_local_csv(args.refresh_csv))))))
            return
        if args.rescue:   # the sites this run takes over: their earlier failure is replaced by this run's result
            rescued = [s.url for s in sites_to_scan(args, load_sites(args.csv or str(ensure_local_csv(args.refresh_csv))))]
        jobs, failed = asyncio.run(run(args))
        if args.dump_jobs:
            dump_shard(jobs, failed, args.dump_jobs, rescued)
            return
    html_path = write_outputs(jobs, failed, args.out, [k.strip() for k in args.keywords.split(",") if k.strip()])
    for j in jobs:
        print(f"{j.company} | {j.title} | {j.location} | {j.url}")
    if args.open:
        webbrowser.open(html_path.resolve().as_uri())


if __name__ == "__main__":
    main()
