"""Offline unit tests for workday_india_jobs.py (no network: HTTP is faked with httpx.MockTransport).

    cd ATS/workday-india-jobs && python3 -m unittest discover -s tests -v

Needs httpx (the script itself needs it); the tests are skipped when it is not installed.
"""
import argparse
import asyncio
import csv
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    import httpx
    import workday_india_jobs as w
except ModuleNotFoundError as exc:  # pragma: no cover
    raise unittest.SkipTest(f"missing dependency: {exc}")


async def no_sleep(_seconds):
    """Stand-in for asyncio.sleep so pauses and backoff cost no real time."""


def read_csv(path):
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def india_facets():
    return [{"facetParameter": "locationCountry", "descriptor": "Country",
             "values": [{"descriptor": "India", "id": "IN1", "count": 3}]}]


SITE = w.Site("Acme", "https://acme.wd1.myworkdayjobs.com/Careers", "acme", "wd1", "Careers")


def make_scraper(handler, keywords=("devops",), match="description", details=True, max_days=14, rate=0,
                 fetch_all_max=0, probe_days=0):
    s = w.Scraper(list(keywords), match, 5, 5.0, details, max_days, rate=rate, fetch_all_max=fetch_all_max,
                  probe_days=probe_days)
    s.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return s


def tenant_handler(jobs, details, facets=None):
    """Fake Workday tenant. `jobs`: {externalPath: (title, postedOn)}; `details`: {externalPath: description html}."""
    def handler(req):
        if req.method == "POST":
            body = json.loads(req.content)
            posts = [{"title": t, "externalPath": p, "locationsText": "Pune, India", "postedOn": posted,
                      "bulletFields": ["R" + p[-1]]} for p, (t, posted) in jobs.items()] if body["searchText"] else []
            return httpx.Response(200, json={"facets": india_facets() if facets is None else facets,
                                             "total": len(posts), "jobPostings": posts})
        path = req.url.path.split("/Careers", 1)[1]
        if path not in details:
            return httpx.Response(404, text="not found")
        return httpx.Response(200, json={"jobPostingInfo": {
            "location": "Pune, India", "startDate": date.today().isoformat(),
            "jobReqId": "R" + path[-1], "jobDescription": details[path]}})
    return handler


class Helpers(unittest.TestCase):
    def test_keyword_regex_is_whole_word(self):
        rx = w.keyword_regex("sre")
        self.assertTrue(rx.search("Senior SRE Engineer"))
        self.assertFalse(rx.search("Sreeram"))
        self.assertFalse(rx.search("misrepresent"))

    def test_keyword_regex_phrase_matches_any_whitespace(self):
        rx = w.keyword_regex("AI engineer")
        self.assertTrue(rx.search("Applied ai   engineer II"))
        self.assertFalse(rx.search("AI engineering lead"))
        self.assertFalse(w.keyword_regex("Ai enginer").search("Applied AI Engineer"))  # a typo never matches

    def test_html_to_text(self):
        self.assertEqual(w.html_to_text("<p>Hello&nbsp;<b>world</b></p>\n<li>x &amp; y</li>"), "Hello world x & y")

    def test_posted_date(self):
        today = date.today()
        self.assertEqual(w.posted_date("2026-01-05"), date(2026, 1, 5))
        self.assertEqual(w.posted_date("Posted Today"), today)
        self.assertEqual(w.posted_date("Posted Yesterday").toordinal(), today.toordinal() - 1)
        self.assertEqual(w.posted_date("Posted 3 Days Ago").toordinal(), today.toordinal() - 3)
        self.assertEqual(w.posted_date("Posted 30+ Days Ago").toordinal(), today.toordinal() - 30)
        self.assertIsNone(w.posted_date(""))
        self.assertIsNone(w.posted_date("whenever"))

    def test_too_old(self):
        self.assertTrue(w.too_old("Posted 30+ Days Ago", 14))
        self.assertFalse(w.too_old("Posted 3 Days Ago", 14))
        self.assertFalse(w.too_old("Posted 30+ Days Ago", 0))  # 0 = no limit
        self.assertFalse(w.too_old("", 14))  # unknown date is kept

    def test_cities_of_merges_aliases(self):
        self.assertEqual(w.cities_of("Bengaluru, India | Gurugram, India"), ["Bangalore", "Gurgaon"])
        self.assertEqual(w.cities_of("Indianapolis, IN"), [])

    def test_retryable_reasons(self):
        for r in ("HTTP 429", "HTTP 503", "ConnectError", "ReadTimeout", "partial: HTTP 429", "partial: ReadError"):
            self.assertTrue(w.retryable(r), r)
        for r in ("HTTP 404", "HTTP 422", "HTTP 401", "invalid JSON", "HTTP 303 -> https://x/maintenance"):
            self.assertFalse(w.retryable(r), r)


class IndiaFilter(unittest.TestCase):
    def test_location_named_only_by_state_is_india(self):
        # Sandoz: the only location facet is "Locations" > "Telangana (Sandoz)": no "India", no city
        facets = [{"facetParameter": "locationMainGroup", "descriptor": None, "values": [
            {"descriptor": "Locations", "values": [
                {"descriptor": "Telangana (Sandoz)", "id": "TG", "count": 12},
                {"descriptor": "Kundl (Sandoz)", "id": "KU", "count": 5}]}]}]
        self.assertEqual(w.india_filter(facets), ({"locationMainGroup": ["TG"]}, 12))

    def test_country_facet_wins(self):
        facets = [{"facetParameter": "locationCountry", "descriptor": "Country", "values": [
            {"descriptor": "United States", "id": "US", "count": 9}, {"descriptor": "India", "id": "IN", "count": 4}]},
            {"facetParameter": "locations", "descriptor": "Locations", "values": [
                {"descriptor": "Pune", "id": "PN", "count": 2}]}]
        self.assertEqual(w.india_filter(facets), ({"locationCountry": ["IN"]}, 4))

    def test_nested_groups_are_searched(self):
        facets = [{"facetParameter": "locationMainGroup", "descriptor": "Location", "values": [
            {"facetParameter": "locationCountry", "descriptor": "Country",
             "values": [{"descriptor": "India", "id": "IN", "count": 7}]}]}]
        self.assertEqual(w.india_filter(facets), ({"locationCountry": ["IN"]}, 7))

    def test_falls_back_to_indian_cities(self):
        facets = [{"facetParameter": "locations", "descriptor": "Locations", "values": [
            {"descriptor": "Hyderabad", "id": "H", "count": 2}, {"descriptor": "Pune", "id": "P", "count": 1},
            {"descriptor": "London", "id": "L", "count": 50}]}]
        applied, total = w.india_filter(facets)
        self.assertEqual(applied, {"locations": ["H", "P"]})
        self.assertEqual(total, 3)

    def test_indiana_is_not_india(self):
        facets = [{"facetParameter": "locations", "descriptor": "Locations", "values": [
            {"descriptor": "IN - Indianapolis", "id": "I", "count": 5}, {"descriptor": "Indiana", "id": "J", "count": 5}]}]
        self.assertEqual(w.india_filter(facets), ({}, 0))

    def test_no_facets(self):
        self.assertEqual(w.india_filter([]), ({}, 0))


class SitesCsv(unittest.TestCase):
    def test_myworkdaysite_row_is_not_a_duplicate_of_the_same_named_myworkdayjobs_row(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "sites.csv"
            p.write_text("name,slug,url\n"
                         "Wf,wf/wellsfargojobs,https://wf.wd1.myworkdayjobs.com/wellsfargojobs\n"
                         "Wells Fargo,wf/WellsFargoJobs,https://wd1.myworkdaysite.com/recruiting/wf/WellsFargoJobs\n",
                         encoding="utf-8")
            sites = w.load_sites(str(p))
        self.assertEqual([s.shared for s in sites], [False, True])
        self.assertEqual(sites[0].api, "https://wf.wd1.myworkdayjobs.com/wday/cxs/wf/wellsfargojobs")
        self.assertEqual(sites[1].api, "https://wd1.myworkdaysite.com/wday/cxs/wf/WellsFargoJobs")

    def test_load_sites_parses_dedupes_and_skips_bad_urls(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "sites.csv"
            p.write_text("name,slug,url\n"
                         "Acme,acme/x,https://acme.wd1.myworkdayjobs.com/Careers\n"
                         "Acme again,acme/x,https://ACME.wd1.myworkdayjobs.com/careers\n"       # same site, other case
                         "Loc,loc/x,https://loc.wd5.myworkdayjobs.com/en-US/External\n"          # locale prefix
                         "Bad,bad,https://example.com/jobs\n"
                         ",noname,https://noname.wd3.myworkdayjobs.com/Site\n", encoding="utf-8")
            sites = w.load_sites(str(p))
        self.assertEqual([(s.name, s.tenant, s.instance, s.site) for s in sites],
                         [("Acme", "acme", "wd1", "Careers"), ("Loc", "loc", "wd5", "External"),
                          ("noname", "noname", "wd3", "Site")])
        self.assertEqual(sites[0].api, "https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/Careers")

    def test_ensure_local_csv_downloads_only_when_needed(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "workday.csv"
            resp = mock.Mock(content=b"name,slug,url\n")
            resp.raise_for_status.return_value = resp
            with mock.patch.object(w, "CSV_PATH", path), mock.patch.object(w.httpx, "get", return_value=resp) as get:
                self.assertEqual(w.ensure_local_csv(), path)
                self.assertEqual(get.call_count, 1)          # missing -> downloaded
                self.assertTrue(path.exists())
                w.ensure_local_csv()
                self.assertEqual(get.call_count, 1)          # present -> not downloaded again
                w.ensure_local_csv(refresh=True)
                self.assertEqual(get.call_count, 2)          # --refresh-csv -> downloaded again


class RequestAndRateLimit(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        patcher = mock.patch.object(w.asyncio, "sleep", no_sleep)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.clients = []

    async def asyncTearDown(self):
        for s in self.clients:
            await s.close()

    def scraper(self, handler, **kw):
        s = make_scraper(handler, **kw)
        self.clients.append(s)
        return s

    async def test_client_sends_the_headers_that_avoid_workday_429s(self):
        real = w.Scraper(["devops"], "description", 5, 5.0, True)   # the script's own client, not a test double
        self.clients.append(real)
        self.assertEqual(real.client.headers["content-type"], "application/json")
        self.assertEqual(real.client.headers["accept-encoding"], "identity")

    async def test_success(self):
        s = self.scraper(lambda req: httpx.Response(200, json={"ok": 1}))
        resp, reason = await s._request("GET", "https://x.test/a")
        self.assertEqual((resp.json(), reason), ({"ok": 1}, ""))

    async def test_404_is_not_retried(self):
        calls = []
        s = self.scraper(lambda req: calls.append(1) or httpx.Response(404))
        resp, reason = await s._request("GET", "https://x.test/a")
        self.assertEqual((resp, reason, len(calls)), (None, "HTTP 404", 1))

    async def test_server_error_is_retried_then_reported(self):
        calls = []
        s = self.scraper(lambda req: calls.append(1) or httpx.Response(503))
        resp, reason = await s._request("GET", "https://x.test/a")
        self.assertEqual((resp, reason, len(calls)), (None, "HTTP 503", w.MAX_RETRIES))

    async def test_429_then_success_pauses_everything(self):
        calls = []

        def handler(req):
            calls.append(1)
            return httpx.Response(429) if len(calls) < 3 else httpx.Response(200, json={})
        s = self.scraper(handler, rate=10)
        resp, _ = await s._request("GET", "https://x.test/a")
        self.assertIsNotNone(resp)
        self.assertEqual(len(calls), 3)
        self.assertGreater(s._gate_until, 0)      # a global pause was set
        self.assertGreater(s.interval, 0.1)       # and the request rate was reduced

    async def test_requests_stop_at_the_deadline(self):
        calls = []
        s = self.scraper(lambda req: calls.append(1) or httpx.Response(200, json={}))
        s.deadline = asyncio.get_running_loop().time() - 1
        resp, reason = await s._request("GET", "https://x.test/a")
        self.assertEqual((resp, reason, calls), (None, w.BUDGET_REASON, []))

    async def test_429_forever_gives_up_with_reason(self):
        calls = []
        s = self.scraper(lambda req: calls.append(1) or httpx.Response(429))
        resp, reason = await s._request("GET", "https://x.test/a")
        self.assertEqual((resp, reason, len(calls)), (None, "HTTP 429", w.MAX_429_WAITS))

    async def test_retry_after_header_sets_the_pause(self):
        s = self.scraper(lambda req: httpx.Response(200), rate=0)
        loop = asyncio.get_running_loop()
        s._backoff("45")
        self.assertGreaterEqual(s._gate_until - loop.time(), 44)

    async def test_backoff_escalates_once_per_pause(self):
        s = self.scraper(lambda req: httpx.Response(200), rate=10)
        s._backoff("")
        first_interval, first_penalty = s.interval, s._penalty
        s._backoff("")   # another in-flight request answered 429 during the same pause: no second escalation
        self.assertEqual((s.interval, s._penalty), (first_interval, first_penalty))
        self.assertEqual(first_penalty, 10.0)
        self.assertAlmostEqual(first_interval, 0.2)   # 10 req/s halved to 5 req/s

    async def test_rate_halves_but_never_below_one_request_per_3s(self):
        s = self.scraper(lambda req: httpx.Response(200), rate=10)
        for _ in range(12):
            s._gate_until = 0.0   # pretend each pause ended before the next 429
            s._backoff("")
        self.assertEqual(s.interval, 3.0)
        self.assertEqual(s._penalty, 120.0)

    async def test_rare_429s_only_pause_briefly_and_do_not_halve_the_rate(self):
        s = self.scraper(lambda req: httpx.Response(200), rate=10)
        s._recent.extend([False] * 30)            # healthy history: this 429 is a request over the limit, not a block
        s._recent.append(True)
        s._backoff("")
        self.assertEqual(s._penalty, 0.0)         # no escalating 10..120s pause
        self.assertAlmostEqual(s.interval, 0.125)  # only 25% slower (10 req/s -> 8 req/s)
        loop = asyncio.get_running_loop()
        self.assertLessEqual(s._gate_until - loop.time(), 1.0)

    async def test_sustained_429s_still_escalate(self):
        s = self.scraper(lambda req: httpx.Response(200), rate=10)
        s._recent.extend([True] * 30)
        s._backoff("")
        self.assertEqual(s._penalty, 10.0)

    async def test_a_single_429_among_successes_is_retried_without_a_long_wait(self):
        calls = []

        def handler(req):
            calls.append(1)
            return httpx.Response(429) if len(calls) == 25 else httpx.Response(200, json={})
        slept = []

        async def record(seconds):
            slept.append(seconds)
        s = self.scraper(handler, rate=0)
        with mock.patch.object(w.asyncio, "sleep", record):
            for _ in range(30):
                resp, _ = await s._request("GET", "https://x.test/a")
                self.assertIsNotNone(resp)
        self.assertEqual(len(calls), 31)
        self.assertLess(max(slept), 3.0)          # not the 10s pause of a sustained block

    async def test_rate_recovers_after_clean_requests_but_not_above_ceiling(self):
        s = self.scraper(lambda req: httpx.Response(200, json={}), rate=10)
        s._backoff("")
        slowed = s.interval
        for _ in range(30):
            await s._request("GET", "https://x.test/a")
        self.assertLess(s.interval, slowed)
        for _ in range(600):
            await s._request("GET", "https://x.test/a")
        self.assertAlmostEqual(s.interval, 0.1)       # back at the configured ceiling, not faster

    async def test_pace_spreads_requests_over_time(self):
        slept = []

        async def record(seconds):
            slept.append(seconds)
        s = self.scraper(lambda req: httpx.Response(200), rate=2)   # one request per 0.5s
        with mock.patch.object(w.asyncio, "sleep", record):
            for _ in range(3):
                await s._pace()
        self.assertEqual(len(slept), 2)
        self.assertLess(slept[0], slept[1])
        self.assertGreater(slept[1], 0.5)


class DetailCacheTests(unittest.TestCase):
    def test_roundtrip_and_expiry(self):
        c = w.DetailCache(":memory:", ttl_days=1)
        self.assertIsNone(c.get("u"))
        c.put("u", {"description": "héllo"})
        self.assertEqual(c.get("u"), {"description": "héllo"})
        with mock.patch.object(w.time, "time", return_value=w.time.time() + 2 * 86400):
            self.assertIsNone(c.get("u"))                           # older than the ttl
        c.close()

    def test_persists_on_disk(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "sub" / "c.sqlite"
            c = w.DetailCache(path)
            c.put("u", {"a": 1})
            c.close()
            c2 = w.DetailCache(path)
            self.assertEqual(c2.get("u"), {"a": 1})
            c2.close()


class ScrapeSite(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        patcher = mock.patch.object(w.asyncio, "sleep", no_sleep)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.scrapers = []

    async def asyncTearDown(self):
        for s in self.scrapers:
            await s.close()

    def scraper(self, handler, **kw):
        s = make_scraper(handler, **kw)
        self.scrapers.append(s)
        return s

    async def test_myworkdaysite_site_uses_shared_host_and_tenant_path(self):
        seen = []

        def handler(req):
            seen.append(f"{req.method} {req.url.host}{req.url.path}")
            if req.method == "POST":
                return httpx.Response(200, json={"facets": india_facets(), "total": 1, "jobPostings": [
                    {"title": "DevOps Engineer", "externalPath": "/job/Pune/DevOps_R1", "locationsText": "Pune, India",
                     "postedOn": "Posted Today", "bulletFields": ["R1"]}]})
            return httpx.Response(200, json={"jobPostingInfo": {
                "location": "Pune, India", "startDate": date.today().isoformat(), "jobReqId": "R1",
                "jobDescription": "<p>x</p>"}})
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "sites.csv"
            p.write_text("name,slug,url\nWells Fargo,wf/WellsFargoJobs,"
                         "https://wd1.myworkdaysite.com/recruiting/wf/WellsFargoJobs\n", encoding="utf-8")
            site = w.load_sites(str(p))[0]
        self.assertEqual((site.tenant, site.instance, site.site), ("wf", "wd1", "WellsFargoJobs"))
        jobs = await self.scraper(handler).scrape_site(site)
        self.assertEqual([j.title for j in jobs], ["DevOps Engineer"])
        self.assertEqual(jobs[0].url, "https://wd1.myworkdaysite.com/recruiting/wf/WellsFargoJobs/job/Pune/DevOps_R1")
        self.assertIn("POST wd1.myworkdaysite.com/wday/cxs/wf/WellsFargoJobs/jobs", seen)
        self.assertIn("GET wd1.myworkdaysite.com/wday/cxs/wf/WellsFargoJobs/job/Pune/DevOps_R1", seen)
        self.assertEqual(await self.scraper(handler).discover_sites(site), ([], []))  # no robots.txt lookup

    async def test_title_and_description_matches(self):
        handler = tenant_handler(
            jobs={"/job/a1": ("Senior DevOps Engineer", "Posted Today"),
                  "/job/b2": ("Platform Engineer", "Posted 2 Days Ago"),
                  "/job/c3": ("Accountant", "Posted 2 Days Ago")},
            details={"/job/a1": "<p>x</p>", "/job/b2": "<p>You will run DevOps pipelines.</p>",
                     "/job/c3": "<p>Bookkeeping only.</p>"})
        s = self.scraper(handler)
        jobs = {j.title: j for j in await s.scrape_site(SITE)}
        self.assertEqual(set(jobs), {"Senior DevOps Engineer", "Platform Engineer"})
        self.assertTrue(jobs["Senior DevOps Engineer"].in_title)
        self.assertFalse(jobs["Platform Engineer"].in_title)          # keyword only in the description
        self.assertEqual(jobs["Platform Engineer"].keywords, {"devops"})
        self.assertIn("run DevOps pipelines", jobs["Platform Engineer"].description)
        self.assertEqual(s.failed, [])
        self.assertEqual(s.stats["jobs"], 2)

    async def test_keyword_shard_searches_only_its_share_of_the_keywords(self):
        searched = []

        def handler(req):
            if req.method == "POST":
                text = json.loads(req.content)["searchText"]
                searched.append(text)
                return httpx.Response(200, json={"facets": india_facets(), "total": 0, "jobPostings": []})
            return httpx.Response(404)
        kws = ("devops", "sre", "terraform", "kubernetes")
        for i, expected in ((0, ["devops", "terraform"]), (1, ["sre", "kubernetes"])):
            searched.clear()
            s = self.scraper(handler, keywords=kws)
            s.keyword_shard = (i, 2)
            await s.scrape_site(SITE)
            self.assertEqual([t for t in searched if t], expected)   # "" is the probe

    async def test_probe_outcome_is_cached(self):
        calls = []
        status = {"code": 200}

        def handler(req):
            calls.append(req.url.host)
            if status["code"] != 200:
                return httpx.Response(status["code"])
            return httpx.Response(200, json={"facets": [], "total": 0, "jobPostings": []})  # no India facet
        cache = w.DetailCache(":memory:")

        async def probe(code, probe_days=7):
            status["code"] = code
            s = self.scraper(handler, probe_days=probe_days)
            s.cache = cache
            await s.scrape_site(SITE)
            return s
        s = await probe(200)                                  # no India jobs: remembered
        self.assertEqual((len(calls), s.stats["no_india"]), (1, 1))
        s = await probe(200)
        self.assertEqual((len(calls), s.stats["no_india"], s.stats["probe_cached"]), (1, 1, 1))
        await probe(200, probe_days=0)                        # switched off: probes again
        self.assertEqual(len(calls), 2)

        cache.db.execute("DELETE FROM detail")
        calls.clear()
        await probe(404)                                      # failure: reported, but never remembered
        after_first = len(calls)
        s = await probe(404)
        self.assertGreater(len(calls), after_first)           # probed again: a hiccup must not hide a site for days
        self.assertEqual(s.stats["probe_cached"], 0)
        self.assertEqual([r for _, r in s.failed], ["HTTP 404"])
        status["code"] = 200                                  # the site works again: its jobs are found at once
        s = await probe(200)
        self.assertEqual(s.failed, [])

        cache.db.execute("DELETE FROM detail")
        calls.clear()
        await probe(503)                                      # temporary failure: never remembered
        before = len(calls)
        s = await probe(503)
        self.assertGreater(len(calls), before)
        self.assertEqual(s.stats["probe_cached"], 0)

    async def test_audit_flags_a_site_without_india_filter_that_has_india_jobs(self):
        def handler(req):
            body = json.loads(req.content)
            posts = [{"title": "Engineer", "externalPath": "/job/x1", "locationsText": "Pune", "postedOn": "Posted Today"}] \
                if body["searchText"] == "India" else []
            return httpx.Response(200, json={"facets": [], "total": len(posts), "jobPostings": posts})
        s = make_scraper(handler)
        self.scrapers.append(s)
        s.audit = True
        with mock.patch.object(w, "log") as log:
            self.assertEqual(await s.scrape_site(SITE), [])
        self.assertEqual(s.stats["audit_hits"], 1)
        self.assertTrue(any("AUDIT-HIT" in str(c) for c in log.call_args_list))
        s2 = self.scraper(handler)                           # audit off: no extra searches
        await s2.scrape_site(SITE)
        self.assertEqual(s2.stats["audit_hits"], 0)

    async def test_clean_audit_is_cached_so_repeat_runs_do_not_search_again(self):
        calls = []

        def handler(req):
            calls.append(json.loads(req.content)["searchText"])
            return httpx.Response(200, json={"facets": [], "total": 0, "jobPostings": []})
        cache = w.DetailCache(":memory:")

        async def run_once():
            s = self.scraper(handler, probe_days=0)               # probe every time, audit only when due
            s.cache, s.audit = cache, True
            await s.scrape_site(SITE)
            return s
        await run_once()
        self.assertEqual(sorted(calls), sorted(["", *w.AUDIT_TERMS]))   # probe + the audit searches
        calls.clear()
        s = await run_once()
        self.assertEqual(calls, [""])                                    # probe only: the audit is cached
        self.assertEqual(s.stats["audit_cached"], 1)

    async def test_no_india_outcome_expires_but_a_failure_is_never_remembered(self):
        calls = []
        status = {"code": 200}

        def handler(req):
            calls.append(1)
            if status["code"] != 200:
                return httpx.Response(status["code"])
            return httpx.Response(200, json={"facets": [], "total": 0, "jobPostings": []})
        cache = w.DetailCache(":memory:")

        async def probe():
            s = self.scraper(handler, probe_days=0.5)
            s.cache = cache
            await s.scrape_site(SITE)
        await probe()                                          # no India jobs: remembered
        await probe()
        self.assertEqual(len(calls), 1)
        cache.db.execute("UPDATE detail SET fetched = fetched - 13 * 3600")   # 13 hours later
        await probe()                                          # older than 12 h: probed again
        self.assertEqual(len(calls), 2)

        cache.db.execute("DELETE FROM detail")
        status["code"] = 404
        await probe()
        after_first = len(calls)
        await probe()
        self.assertGreater(len(calls), after_first)            # a failed probe is tried again at once

    async def test_alternative_location_filters_are_searched_one_by_one(self):
        # Workday ANDs different facet parameters: the country and a city tree together match nothing (General Mills,
        # Baker Hughes). The jobs live under one of them each, so the results of every parameter are combined.
        facets = [{"facetParameter": "locationCountry", "descriptor": "Country",
                   "values": [{"descriptor": "India", "id": "C-IN", "count": 2}]},
                  {"facetParameter": "locationHierarchy1", "descriptor": "Location",
                   "values": [{"descriptor": "India", "id": "H-IN", "count": 1}]}]
        under = {"locationCountry": {"/job/a1"}, "locationHierarchy1": {"/job/b2"}}   # which param finds which job
        titles = {"/job/a1": "DevOps Engineer", "/job/b2": "SRE DevOps Lead"}

        def handler(req):
            if req.method == "POST":
                body = json.loads(req.content)
                applied = body["appliedFacets"]
                paths = set.intersection(*(under[p] for p in applied)) if applied else set(titles)
                posts = [] if body["limit"] == 1 else [
                    {"title": titles[p], "externalPath": p, "locationsText": "Pune, India", "postedOn": "Posted Today",
                     "bulletFields": ["R1"]} for p in sorted(paths)]
                return httpx.Response(200, json={"facets": facets, "total": len(posts), "jobPostings": posts})
            return httpx.Response(200, json={"jobPostingInfo": {
                "location": "Pune, India", "startDate": date.today().isoformat(), "jobReqId": "R1",
                "jobDescription": "<p>x</p>"}})
        for fetch_all_max in (400, 0):       # listed in full / searched per keyword
            s = self.scraper(handler, keywords=("devops",), fetch_all_max=fetch_all_max)
            found = await s.scrape_site(SITE)
            self.assertEqual(sorted(j.title for j in found), ["DevOps Engineer", "SRE DevOps Lead"], fetch_all_max)
            self.assertEqual(s.failed, [])

    async def test_renewed_posting_is_kept_although_its_first_publication_date_is_old(self):
        # Workday lists "Posted 6 Days Ago" for a posting that was renewed, while the detail's startDate stays the
        # original publication date (22 days ago here). The listing's date decides, as in Workday's own list.
        old = (date.today() - timedelta(days=22)).isoformat()
        jobs = {"/job/a1": ("Site Reliability Engineer", "Posted 6 Days Ago"),    # keyword in the title
                "/job/b2": ("Platform Engineer", "Posted 6 Days Ago")}             # keyword only in the description

        def handler(req):
            if req.method == "POST":
                body = json.loads(req.content)
                posts = [] if body["limit"] == 1 else [
                    {"title": t, "externalPath": p, "locationsText": "Pune, India", "postedOn": posted,
                     "bulletFields": ["R" + p[-1]]} for p, (t, posted) in jobs.items()]
                return httpx.Response(200, json={"facets": india_facets(), "total": len(posts), "jobPostings": posts})
            return httpx.Response(200, json={"jobPostingInfo": {
                "location": "Pune, India", "startDate": old, "jobReqId": "R1",
                "jobDescription": "<p>We run DevOps and SRE.</p>"}})
        s = self.scraper(handler, keywords=("devops", "site reliability"), fetch_all_max=400)
        found = {j.title: j for j in await s.scrape_site(SITE)}
        self.assertEqual(set(found), {"Site Reliability Engineer", "Platform Engineer"})
        expected = (date.today() - timedelta(days=6)).isoformat()
        self.assertEqual({j.posted for j in found.values()}, {expected})   # shown as the date the listing means

    async def test_small_site_is_listed_once_and_matched_on_titles_and_descriptions(self):
        jobs = {"/job/a1": ("Senior DevOps Engineer", "Posted Today"),
                "/job/b2": ("Platform Engineer", "Posted 2 Days Ago"),   # keyword only in the description
                "/job/c3": ("Accountant", "Posted 2 Days Ago"),
                "/job/d4": ("Old Platform Engineer", "Posted 30+ Days Ago")}   # too old: no detail request
        searches = []

        def handler(req):
            if req.method == "POST":
                body = json.loads(req.content)
                searches.append(body["searchText"])
                posts = [] if body["limit"] == 1 else [
                    {"title": t, "externalPath": p, "locationsText": "Pune, India", "postedOn": posted,
                     "bulletFields": ["R" + p[-1]]} for p, (t, posted) in jobs.items()]
                return httpx.Response(200, json={"facets": india_facets(), "total": len(posts), "jobPostings": posts})
            details.append(req.url.path)
            text = "We run DevOps." if req.url.path.endswith("b2") else "Bookkeeping."
            return httpx.Response(200, json={"jobPostingInfo": {
                "location": "Pune, India", "startDate": date.today().isoformat(), "jobReqId": "R1",
                "jobDescription": f"<p>{text}</p>"}})
        details = []
        s = self.scraper(handler, keywords=("devops", "sre", "kubernetes"), fetch_all_max=400)
        found = {j.title: j for j in await s.scrape_site(SITE)}
        self.assertEqual(set(found), {"Senior DevOps Engineer", "Platform Engineer"})
        self.assertEqual(found["Platform Engineer"].keywords, {"devops"})
        self.assertFalse(found["Platform Engineer"].in_title)
        self.assertEqual(searches, ["", ""])             # the probe and ONE listing, not one search per keyword
        self.assertEqual(s.stats["bulk_sites"], 1)
        self.assertEqual(sorted(p.rsplit("/", 1)[1] for p in details), ["a1", "b2", "c3"])   # not the too-old d4

        searches.clear()
        s = self.scraper(handler, keywords=("devops",), match="title", fetch_all_max=400)   # title only: no detail requests
        details.clear()
        self.assertEqual([j.title for j in await s.scrape_site(SITE)], ["Senior DevOps Engineer"])
        self.assertEqual([p for p in details if p.rsplit("/", 1)[1] in ("b2", "c3")], [])

        searches.clear()
        s = self.scraper(handler, keywords=("devops", "sre", "kubernetes"), fetch_all_max=2)   # 3 India jobs > 2
        await s.scrape_site(SITE)
        self.assertEqual(searches, ["", "devops", "sre", "kubernetes"])
        self.assertEqual(s.stats["bulk_sites"], 0)

    async def test_small_site_with_many_unread_jobs_uses_keyword_search_for_descriptions(self):
        jobs = {"/job/a1": ("Senior DevOps Engineer", "Posted Today"),
                "/job/b2": ("Platform Engineer", "Posted 2 Days Ago"),
                "/job/c3": ("Accountant", "Posted 2 Days Ago"),
                "/job/d4": ("Nurse", "Posted 2 Days Ago"),
                "/job/e5": ("Driver", "Posted 2 Days Ago")}
        searches, details = [], []

        def handler(req):
            if req.method == "POST":
                body = json.loads(req.content)
                text = body["searchText"]
                searches.append(text)
                if body["limit"] == 1:
                    chosen = []
                elif text == "":
                    chosen = list(jobs)
                else:
                    chosen = ["/job/a1", "/job/b2"]               # what Workday's own full-text search finds
                posts = [{"title": jobs[p][0], "externalPath": p, "locationsText": "Pune, India",
                          "postedOn": jobs[p][1], "bulletFields": ["R" + p[-1]]} for p in chosen]
                return httpx.Response(200, json={"facets": india_facets(), "total": len(posts), "jobPostings": posts})
            details.append(req.url.path.rsplit("/", 1)[1])
            text = "We run DevOps." if details[-1] == "b2" else "Other work."
            return httpx.Response(200, json={"jobPostingInfo": {
                "location": "Pune, India", "startDate": date.today().isoformat(), "jobReqId": "R1",
                "jobDescription": f"<p>{text}</p>"}})
        s = self.scraper(handler, keywords=("devops",), fetch_all_max=400)
        found = {j.title for j in await s.scrape_site(SITE)}
        self.assertEqual(found, {"Senior DevOps Engineer", "Platform Engineer"})
        self.assertEqual(searches, ["", "", "devops"])    # probe, one listing, one keyword search
        self.assertEqual(sorted(details), ["a1", "b2"])    # 3 unread descriptions (> 1 keyword) were not fetched
        self.assertEqual(s.stats["bulk_searched"], 1)

    async def test_an_empty_description_is_not_cached(self):
        # a hiccup that returns the posting without its description must not hide the posting for the 14 cache days
        state = {"empty": True}
        base = tenant_handler(jobs={"/job/a1": ("Platform Engineer", "Posted Today")},
                              details={"/job/a1": "<p>We run DevOps.</p>"})

        def handler(req):
            if req.method == "GET" and state["empty"]:
                return httpx.Response(200, json={"jobPostingInfo": {"location": "Pune, India", "jobReqId": "R1"}})
            return base(req)
        cache = w.DetailCache(":memory:")
        s = self.scraper(handler)
        s.cache = cache
        self.assertEqual(await s.scrape_site(SITE), [])
        state["empty"] = False
        s2 = self.scraper(handler)
        s2.cache = cache
        self.assertEqual([j.title for j in await s2.scrape_site(SITE)], ["Platform Engineer"])
        cache.close()

    async def test_a_cached_entry_without_description_is_fetched_again(self):
        handler = tenant_handler(jobs={"/job/a1": ("Platform Engineer", "Posted Today")},
                                 details={"/job/a1": "<p>We run DevOps.</p>"})
        cache = w.DetailCache(":memory:")
        cache.put("https://acme.wd1.myworkdayjobs.com/Careers/job/a1",
                  {"location": "Pune, India", "posted": "", "req_id": "R1", "description": ""})   # an old, bad entry
        s = self.scraper(handler)
        s.cache = cache
        self.assertEqual([j.title for j in await s.scrape_site(SITE)], ["Platform Engineer"])
        cache.close()

    async def test_cached_details_are_reused_without_a_detail_request(self):
        detail_calls = []
        base = tenant_handler(jobs={"/job/a1": ("Platform Engineer", "Posted Today")},
                              details={"/job/a1": "<p>We run DevOps.</p>"})

        def handler(req):
            if req.method == "GET":
                detail_calls.append(req.url.path)
            return base(req)
        cache = w.DetailCache(":memory:")
        first = self.scraper(handler)
        first.cache = cache
        second = self.scraper(handler)
        second.cache = cache
        j1 = await first.scrape_site(SITE)
        j2 = await second.scrape_site(SITE)
        self.assertEqual(len(detail_calls), 1)                      # the second run did not fetch the posting again
        self.assertEqual(second.stats["cache_hits"], 1)
        self.assertEqual(second.stats["req_detail"], 0)
        self.assertEqual([(j.title, j.description, j.location, j.req_id) for j in j1],
                         [(j.title, j.description, j.location, j.req_id) for j in j2])
        cache.close()

    async def test_title_mode_skips_description_matches(self):
        handler = tenant_handler(
            jobs={"/job/a1": ("DevOps Engineer", "Posted Today"), "/job/b2": ("Platform Engineer", "Posted Today")},
            details={"/job/a1": "<p>x</p>", "/job/b2": "<p>devops</p>"})
        jobs = await self.scraper(handler, match="title").scrape_site(SITE)
        self.assertEqual([j.title for j in jobs], ["DevOps Engineer"])

    async def test_old_postings_are_dropped_before_any_detail_request(self):
        detail_calls = []
        base = tenant_handler(jobs={"/job/a1": ("DevOps Engineer", "Posted 30+ Days Ago")}, details={"/job/a1": "x"})

        def handler(req):
            if req.method == "GET":
                detail_calls.append(req.url.path)
            return base(req)
        self.assertEqual(await self.scraper(handler).scrape_site(SITE), [])
        self.assertEqual(detail_calls, [])

    async def test_site_without_india_jobs_is_skipped_after_the_probe(self):
        searched = []
        base = tenant_handler(jobs={}, details={}, facets=[])

        def handler(req):
            searched.append(json.loads(req.content)["searchText"])
            return base(req)
        s = self.scraper(handler)
        self.assertEqual(await s.scrape_site(SITE), [])
        self.assertEqual(searched, [""])              # only the probe, no keyword searches
        self.assertEqual(s.stats["no_india"], 1)

    async def test_dead_site_is_reported_with_reason(self):
        s = self.scraper(lambda req: httpx.Response(422))
        self.assertEqual(await s.scrape_site(SITE), [])
        self.assertEqual(s.failed, [(SITE, "HTTP 422")])
        self.assertEqual(s.stats["dead"], 1)

    async def test_failed_description_request_marks_site_partial_instead_of_silently_dropping(self):
        handler = tenant_handler(jobs={"/job/b2": ("Platform Engineer", "Posted Today")}, details={})  # detail -> 404
        s = self.scraper(handler)
        self.assertEqual(await s.scrape_site(SITE), [])
        self.assertEqual(s.failed, [(SITE, w.PARTIAL + "HTTP 404")])

    async def test_failed_later_page_marks_site_partial_but_keeps_what_was_found(self):
        def handler(req):
            if req.method == "POST":
                body = json.loads(req.content)
                if body["offset"] >= w.PAGE_LIMIT:
                    return httpx.Response(404)
                posts = [{"title": "DevOps Engineer", "externalPath": "/job/a1", "locationsText": "Pune, India",
                          "postedOn": "Posted Today", "bulletFields": ["R1"]}] if body["searchText"] else []
                return httpx.Response(200, json={"facets": india_facets(), "total": 45, "jobPostings": posts})
            return httpx.Response(200, json={"jobPostingInfo": {"jobDescription": "x"}})
        s = self.scraper(handler)
        jobs = await s.scrape_site(SITE)
        self.assertEqual([j.title for j in jobs], ["DevOps Engineer"])
        self.assertEqual(s.failed, [(SITE, w.PARTIAL + "HTTP 404")])


class RunAndOutput(unittest.IsolatedAsyncioTestCase):
    def args(self, csv_path, **kw):
        base = dict(keywords="devops", csv=str(csv_path), company=None, max_sites=None, shard="", fetch_all_max=0,
                    probe_days=0, audit=False,
                    refresh_csv=False,
                    match="description", concurrency=5, timeout=5.0, no_details=False, days=14, workers=3,
                    rate=0, retry_passes=2, retry_wait=0, no_cache=True, cache_days=14)
        base.update(kw)
        return argparse.Namespace(**base)

    def write_csv(self, d, n):
        p = Path(d) / "sites.csv"
        p.write_text("name,slug,url\n" + "".join(
            f"T{i},t{i},https://t{i}.wd1.myworkdayjobs.com/Careers\n" for i in range(n)), encoding="utf-8")
        return p

    async def test_failed_sites_are_retried_and_recovered(self):
        fails_left = {"t1": 4}   # t1: 503 more often than a single request retries -> fails pass 1, works in pass 2
        base = tenant_handler(jobs={"/job/a1": ("DevOps Engineer", "Posted Today")}, details={"/job/a1": "x"})

        def handler(req):
            host = req.url.host.split(".")[0]
            if fails_left.get(host, 0) > 0:
                fails_left[host] -= 1
                return httpx.Response(503)
            return base(req)
        real_client = httpx.AsyncClient

        def client(**kw):
            kw["transport"] = httpx.MockTransport(handler)
            return real_client(**kw)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(w.asyncio, "sleep", no_sleep), \
                mock.patch.object(w.httpx, "AsyncClient", client):
            jobs, failed = await w.run(self.args(self.write_csv(d, 3)))
        self.assertEqual(failed, [])
        self.assertEqual(sorted(j.company for j in jobs), ["T0", "T1", "T2"])

    async def test_non_retryable_failures_stay_in_the_failed_list(self):
        real_client = httpx.AsyncClient
        attempts = []

        def handler(req):
            attempts.append(req.url.host)
            return httpx.Response(404)

        def client(**kw):
            kw["transport"] = httpx.MockTransport(handler)
            return real_client(**kw)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(w.asyncio, "sleep", no_sleep), \
                mock.patch.object(w.httpx, "AsyncClient", client):
            jobs, failed = await w.run(self.args(self.write_csv(d, 2)))
        self.assertEqual(jobs, [])
        self.assertEqual([(s.name, r) for s, r in failed], [("T0", "HTTP 404"), ("T1", "HTTP 404")])
        self.assertEqual(len(attempts), 2)            # not retried

    async def test_company_and_max_sites_filters(self):
        real_client = httpx.AsyncClient
        probed = []

        def handler(req):
            probed.append(req.url.host.split(".")[0])
            return httpx.Response(200, json={"facets": [], "total": 0, "jobPostings": []})

        def client(**kw):
            kw["transport"] = httpx.MockTransport(handler)
            return real_client(**kw)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(w.httpx, "AsyncClient", client):
            csv_path = self.write_csv(d, 5)
            await w.run(self.args(csv_path, company="t3"))
            self.assertEqual(probed, ["t3"])
            probed.clear()
            await w.run(self.args(csv_path, max_sites=2))
            self.assertEqual(sorted(probed), ["t0", "t1"])

    async def test_time_budget_lists_unscanned_sites_as_failed(self):
        real_client = httpx.AsyncClient
        probed = []

        def handler(req):
            probed.append(req.url.host)
            return httpx.Response(200, json={"facets": [], "total": 0, "jobPostings": []})

        def client(**kw):
            kw["transport"] = httpx.MockTransport(handler)
            return real_client(**kw)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(w.httpx, "AsyncClient", client):
            jobs, failed = await w.run(self.args(self.write_csv(d, 3), max_minutes=1e-9))
        self.assertEqual((jobs, probed), ([], []))
        self.assertEqual([s.name for s, _ in failed], ["T0", "T1", "T2"])
        self.assertTrue(all("time budget" in r and not w.retryable(r) for _, r in failed))

    async def test_private_or_renamed_site_is_replaced_by_the_public_sites_in_robots_txt(self):
        real_client = httpx.AsyncClient
        robots = ("Sitemap: https://t0.wd1.myworkdayjobs.com/Careers/siteMap.xml\n"
                  "Sitemap: https://t0.wd1.myworkdayjobs.com/PublicSite/siteMap.xml\n"
                  "Sitemap: https://t0.wd1.myworkdayjobs.com/PRIVATE/siteMap.xml\n"
                  "User-agent: *\nDisallow: /refreshFacet/\n")
        scanned = []

        def handler(req):
            if req.url.path == "/robots.txt":
                return httpx.Response(200, text=robots)
            site = req.url.path.split("/jobs")[0].rsplit("/", 1)[-1]
            scanned.append(site)
            if site in ("Careers", "PRIVATE"):
                return httpx.Response(403, json={"errorCode": "S22"})
            posts = [{"title": "DevOps Engineer", "externalPath": "/job/x1", "locationsText": "Pune, India",
                      "postedOn": "Posted Today", "bulletFields": ["R1"]}]
            return httpx.Response(200, json={"facets": india_facets(), "total": 1, "jobPostings": posts})

        def client(**kw):
            kw["transport"] = httpx.MockTransport(handler)
            return real_client(**kw)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(w.asyncio, "sleep", no_sleep), \
                mock.patch.object(w.httpx, "AsyncClient", client):
            jobs, failed = await w.run(self.args(self.write_csv(d, 1), discover=True, match="title"))
        self.assertEqual([j.title for j in jobs], ["DevOps Engineer"])
        self.assertIn("PublicSite", scanned)
        self.assertEqual(failed, [])      # neither the private listed site nor the private one robots.txt names

    async def test_discovery_skips_sites_already_in_the_list_and_stays_off_by_default(self):
        real_client = httpx.AsyncClient
        robots = ("Sitemap: https://t0.wd1.myworkdayjobs.com/Careers/siteMap.xml\n"
                  "Sitemap: https://t0.wd1.myworkdayjobs.com/other/siteMap.xml\n")
        seen = []

        def handler(req):
            seen.append(req.url.path)
            if req.url.path == "/robots.txt":
                return httpx.Response(200, text=robots)
            return httpx.Response(404, json={"errorCode": "S21"})

        def client(**kw):
            kw["transport"] = httpx.MockTransport(handler)
            return real_client(**kw)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(w.asyncio, "sleep", no_sleep), \
                mock.patch.object(w.httpx, "AsyncClient", client):
            csv_path = Path(d) / "sites.csv"
            csv_path.write_text("name,slug,url\nT0,t0,https://t0.wd1.myworkdayjobs.com/Careers\n"
                                "T0b,t0,https://t0.wd1.myworkdayjobs.com/Other\n", encoding="utf-8")
            await w.run(self.args(csv_path))                            # discover not set: no robots.txt request
            self.assertNotIn("/robots.txt", seen)
            _, failed = await w.run(self.args(csv_path, discover=True))
        # robots.txt only names a site that is itself in the list and failing: it is no replacement, both stay failed
        self.assertEqual(sorted(s.site for s, _ in failed), ["Careers", "Other"])

    async def test_shards_split_the_sites_and_merge_back(self):
        real_client = httpx.AsyncClient
        probed = []

        def handler(req):
            probed.append(req.url.host.split(".")[0])
            return httpx.Response(200, json={"facets": [], "total": 0, "jobPostings": []})

        def client(**kw):
            kw["transport"] = httpx.MockTransport(handler)
            return real_client(**kw)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(w.httpx, "AsyncClient", client):
            csv_path = self.write_csv(d, 5)
            await w.run(self.args(csv_path, shard="1/2"))
            self.assertEqual(sorted(probed), ["t1", "t3"])
            probed.clear()
            await w.run(self.args(csv_path, shard="0/2"))
            self.assertEqual(sorted(probed), ["t0", "t2", "t4"])

    def test_dumped_shards_are_merged(self):
        site = w.Site("T0", "https://t0.wd1.myworkdayjobs.com/Careers", "t0", "wd1", "Careers")
        with tempfile.TemporaryDirectory() as d:
            for i, kw in enumerate(("devops", "sre")):
                job = w.Job("A", "s", "DevOps SRE", "Pune", "2026-12-01", "R1", "https://h.wd1.myworkdayjobs.com/s/job/x",
                            keywords={kw}, in_title=True, external_path="/job/x")
                w.dump_shard([job], [(site, "HTTP 429")], str(Path(d) / f"{i}.json"))
            jobs, failed = w.load_shards(d)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].keywords, {"devops", "sre"})
        self.assertEqual([(s.name, r) for s, r in failed], [("T0", "HTTP 429")] * 2)

    def test_merge_replaces_a_failure_that_a_rescue_run_took_over(self):
        t0 = w.Site("T0", "https://t0.wd1.myworkdayjobs.com/Careers", "t0", "wd1", "Careers")
        t1 = w.Site("T1", "https://t1.wd1.myworkdayjobs.com/Careers", "t1", "wd1", "Careers")
        t2 = w.Site("T2", "https://t2.wd1.myworkdayjobs.com/Careers", "t2", "wd1", "Careers")
        job = w.Job("A", "s", "DevOps", "Pune", "2026-12-01", "R1", "https://t0.wd1.myworkdayjobs.com/s/job/x",
                    keywords={"devops"}, in_title=True, external_path="/job/x")
        with tempfile.TemporaryDirectory() as d:
            w.dump_shard([], [(t0, w.BUDGET_REASON + ", not scanned"), (t1, "HTTP 429"), (t2, "HTTP 404")],
                         str(Path(d) / "0.json"))
            # the rescue run scanned t0 (found a job), t1 (still rate limited) and t2 (still HTTP 404)
            w.dump_shard([job], [(t1, "HTTP 429"), (t2, "HTTP 404")], str(Path(d) / "rescue-0.json"),
                         rescued=[t0.url, t1.url, t2.url])
            self.assertEqual([s.name for s in w.rescue_sites(d)], ["T0", "T1", "T2"])   # HTTP 404 is rescued too
            jobs, failed = w.load_shards(d)
        self.assertEqual(len(jobs), 1)
        # t0 recovered; the first failures of t1 and t2 are replaced by the rescue run's (not duplicated)
        self.assertEqual(sorted((s.name, r) for s, r in failed), [("T1", "HTTP 429"), ("T2", "HTTP 404")])

    async def test_heavy_sites_are_left_to_the_heavy_runners(self):
        real_client = httpx.AsyncClient
        probed = []
        searched = []

        def handler(req):
            probed.append(req.url.host.split(".")[0])
            if req.method == "POST" and json.loads(req.content)["searchText"]:
                searched.append(json.loads(req.content)["searchText"])
            return httpx.Response(200, json={"facets": india_facets(), "total": 0, "jobPostings": []})

        def client(**kw):
            kw["transport"] = httpx.MockTransport(handler)
            return real_client(**kw)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(w.httpx, "AsyncClient", client):
            p = Path(d) / "sites.csv"
            p.write_text("name,slug,url\nAccenture,accenture/ac,https://accenture.wd103.myworkdayjobs.com/ac\n"
                         "Avanade,accenture/av,https://accenture.wd103.myworkdayjobs.com/av\n"
                         "Acme,acme/c,https://acme.wd1.myworkdayjobs.com/c\n", encoding="utf-8")
            kws = "devops,sre,terraform,kubernetes"
            await w.run(self.args(p, keywords=kws, heavy="accenture"))                  # a normal runner
            self.assertEqual(sorted(set(probed)), ["acme"])
            probed.clear()
            searched.clear()
            await w.run(self.args(p, keywords=kws, heavy="accenture", keyword_shard="1/2"))   # a heavy runner
            self.assertEqual(sorted(set(probed)), ["accenture"])                       # both Accenture sites, not Acme
            self.assertEqual(sorted(set(searched)), ["kubernetes", "sre"])

    def test_heavy_rescue_takes_over_only_what_its_own_heavy_runner_failed(self):
        ac = w.Site("Accenture", "https://accenture.wd103.myworkdayjobs.com/ac", "accenture", "wd103", "ac")
        other = w.Site("Acme", "https://acme.wd1.myworkdayjobs.com/c", "acme", "wd1", "c")
        listed = [ac, other]
        with tempfile.TemporaryDirectory() as d:
            w.dump_shard([], [(ac, w.PARTIAL + "HTTP 500")], str(Path(d) / "heavy-0.json"))   # heavy runner 0 failed
            w.dump_shard([], [], str(Path(d) / "heavy-1.json"))
            w.dump_shard([], [(other, "HTTP 429")], str(Path(d) / "3.json"))
            sites = lambda **kw: [s.name for s in w.sites_to_scan(self.args(Path(d) / "x.csv", rescue=d, **kw), listed)]  # noqa: E731
            self.assertEqual(sites(heavy="accenture", keyword_shard="0/2"), ["Accenture"])
            self.assertEqual(sites(heavy="accenture", keyword_shard="1/2"), [])         # runner 1 had nothing to redo
            self.assertEqual(sites(heavy="accenture"), ["Acme"])                         # the normal rescue leaves it out
            self.assertEqual(sites(), ["Accenture", "Acme"])

    def test_count_rescue_prints_how_many_sites_a_rescue_would_scan(self):
        sites = [w.Site(n, f"https://{n.lower()}.wd1.myworkdayjobs.com/c", n.lower(), "wd1", "c")
                 for n in ("A", "B", "C", "Accenture")]
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "sites.csv"
            p.write_text("name,slug,url\n" + "".join(f"{s.name},{s.tenant}/{s.site},{s.url}\n" for s in sites),
                         encoding="utf-8")
            w.dump_shard([], [(sites[0], "HTTP 429"), (sites[1], w.BUDGET_REASON + ", not scanned"),
                              (sites[3], "HTTP 429")], str(Path(d) / "0.json"))
            out = io.StringIO()
            argv = ["prog", "-k", "devops", "--csv", str(p), "--rescue", d, "--heavy", "accenture", "--count-rescue"]
            with mock.patch.object(sys, "argv", argv), redirect_stdout(out):
                w.main()
        self.assertEqual(out.getvalue().strip(), "2")   # A and B; the heavy site is left to its own runner

    def test_merge_expects_the_heavy_runners_and_merges_their_jobs(self):
        ac = w.Site("Accenture", "https://accenture.wd103.myworkdayjobs.com/ac", "accenture", "wd103", "ac")
        other = w.Site("Acme", "https://acme.wd1.myworkdayjobs.com/c", "acme", "wd1", "c")
        job = lambda kw: w.Job("Accenture", "ac", "SRE", "Pune", "2026-12-01", "R1",     # noqa: E731
                               "https://accenture.wd103.myworkdayjobs.com/ac/job/x", keywords={kw},
                               in_title=True, external_path="/job/x")
        with tempfile.TemporaryDirectory() as d:
            w.dump_shard([], [], str(Path(d) / "0.json"))
            w.dump_shard([job("sre")], [], str(Path(d) / "heavy-0.json"))
            w.dump_shard([job("devops")], [], str(Path(d) / "heavy-1.json"))   # the same posting, found by both
            jobs, failed = w.load_shards(d, 1, [ac, other], expect_heavy=2, heavy="accenture")
            self.assertEqual([(j.title, sorted(j.keywords)) for j in jobs], [("SRE", ["devops", "sre"])])
            self.assertEqual(failed, [])
            (Path(d) / "heavy-1.json").unlink()                                 # a heavy runner crashed
            jobs, failed = w.load_shards(d, 1, [ac, other], expect_heavy=2, heavy="accenture")
            self.assertEqual([(s.name, r) for s, r in failed], [("Accenture", w.SHARD_LOST)])   # not Acme
    def test_report_banner_lists_failed_sites_with_their_error(self):
        a = w.Site("Dell", "https://dell.wd1.myworkdayjobs.com/external", "dell", "wd1", "external")
        b = w.Site("Visa", "https://visa.wd5.myworkdayjobs.com/Visa", "visa", "wd5", "Visa")
        c = w.Site("Evil</script>", "https://e.wd1.myworkdayjobs.com/x", "e", "wd1", "x")
        failed = [(a, "HTTP 422"), (b, w.PARTIAL + "HTTP 429"), (c, "HTTP 403"), (a, "HTTP 422")]
        rows = w.failed_rows(failed)
        self.assertEqual([(r["name"], r["reason"], r["permanent"]) for r in rows],
                         [("Dell", "HTTP 422", True), ("Evil</script>", "HTTP 403", True),
                          ("Visa", "partial: HTTP 429", False)])      # one row per site; 429 is temporary
        self.assertIn("deactivated", rows[0]["meaning"])
        page = w.render_html([], ["devops"], failed)
        self.assertIn('id="failed"', page)
        self.assertIn('"name": "Dell"', page)
        self.assertNotIn("Evil</script>", page)                      # cannot close the script tag
        self.assertIn("const FAILED = [];", w.render_html([], ["devops"]))   # no failures: banner stays hidden

    def test_missing_shard_file_is_reported_as_not_scanned(self):
        sites = [w.Site(f"T{i}", f"https://t{i}.wd1.myworkdayjobs.com/Careers", f"t{i}", "wd1", "Careers")
                 for i in range(6)]
        with tempfile.TemporaryDirectory() as d:
            w.dump_shard([], [], str(Path(d) / "0.json"))     # shard 1/2 crashed: no 1.json
            jobs, failed = w.load_shards(d, expect=2, listed=sites)
            self.assertEqual(sorted((s.name, r) for s, r in failed),
                             [("T1", w.SHARD_LOST), ("T3", w.SHARD_LOST), ("T5", w.SHARD_LOST)])
            self.assertFalse(w.rescuable(w.SHARD_LOST))
            with self.assertRaises(SystemExit):               # without --expect-shards nothing changes
                w.load_shards(tempfile.mkdtemp())
        with tempfile.TemporaryDirectory() as d:             # every shard crashed: still a report
            jobs, failed = w.load_shards(d, expect=2, listed=sites)
            self.assertEqual((jobs, len(failed)), ([], 6))

    async def test_rescue_run_scans_only_the_failed_sites_of_its_shard(self):
        real_client = httpx.AsyncClient
        probed = []

        def handler(req):
            probed.append(req.url.host.split(".")[0])
            return httpx.Response(200, json={"facets": [], "total": 0, "jobPostings": []})

        def client(**kw):
            kw["transport"] = httpx.MockTransport(handler)
            return real_client(**kw)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(w.httpx, "AsyncClient", client):
            sites = [w.Site(f"T{i}", f"https://t{i}.wd1.myworkdayjobs.com/Careers", f"t{i}", "wd1", "Careers")
                     for i in range(4)]
            w.dump_shard([], [(sites[0], "HTTP 429"), (sites[1], w.BUDGET_REASON), (sites[2], "HTTP 404"),
                              (sites[3], w.PARTIAL + "HTTP 503")], str(Path(d) / "0.json"))
            await w.run(self.args(self.write_csv(d, 1), rescue=d, shard="0/2"))
            self.assertEqual(sorted(probed), ["t0", "t2"])      # all four are rescuable (404 too); shard 0/2 = every 2nd
            probed.clear()
            await w.run(self.args(self.write_csv(d, 1), rescue=d, shard="1/2"))
            self.assertEqual(sorted(probed), ["t1", "t3"])

    def test_same_posting_on_two_sites_is_deduplicated(self):
        # run() keys on (host, external_path); two Job objects for one posting merge their keywords
        a = w.Job("A", "s1", "DevOps", "Pune", "Posted Today", "R1", "https://h.wd1.myworkdayjobs.com/s1/job/x",
                  keywords={"devops"}, external_path="/job/x")
        b = w.Job("A", "s2", "DevOps", "Pune", "Posted Today", "R1", "https://h.wd1.myworkdayjobs.com/s2/job/x",
                  keywords={"sre"}, external_path="/job/x")
        unique = {}
        for j in (a, b):
            key = (w.urlsplit(j.url).hostname or "", j.external_path)
            if key in unique:
                unique[key].keywords |= j.keywords
            else:
                unique[key] = j
        self.assertEqual(len(unique), 1)
        self.assertEqual(next(iter(unique.values())).keywords, {"devops", "sre"})


class Outputs(unittest.TestCase):
    def job(self):
        return w.Job("Acme", "Careers", "DevOps Engineer", "Pune, India", date.today().isoformat(), "R1",
                     "https://acme.wd1.myworkdayjobs.com/Careers/job/x", keywords={"devops"}, in_title=True,
                     external_path="/job/x", description="devops pipelines")

    def test_outputs_go_into_a_date_folder(self):
        with tempfile.TemporaryDirectory() as d:
            html_path = w.write_outputs([self.job()], [(SITE, "HTTP 429")], d, ["devops"])
            folder = Path(d) / datetime.now().strftime("%Y-%m-%d")
            self.assertEqual(html_path.parent, folder)
            self.assertEqual(html_path.suffix, ".html")
            names = sorted(p.name.split("_20")[0] for p in folder.iterdir())
            self.assertEqual(names, ["workday_failed_sites", "workday_india_jobs", "workday_india_jobs",
                                     "workday_india_jobs"])
            rows = read_csv(next(folder.glob("workday_india_jobs_*.csv")))
            self.assertEqual((rows[0]["company"], rows[0]["keywords"]), ("Acme", "devops"))
            failed = read_csv(next(folder.glob("workday_failed_sites_*.csv")))
            self.assertEqual(failed[0]["reason"], "HTTP 429")
            self.assertIn("DevOps Engineer", html_path.read_text(encoding="utf-8"))

    def test_html_escapes_script_end_tag(self):
        j = self.job()
        j.title = "</script><b>x"
        page = w.render_html([{"company": "A", "title": j.title, "location": "", "posted": "", "req_id": "",
                               "time_type": "", "url": "", "keywords": ["k"], "in_title": True}], ["k"])
        self.assertNotIn("</script><b>", page)

    def test_work_mode(self):
        wm = w.work_mode
        self.assertEqual(wm({"title": "SRE", "location": "Remote - India"}), "remote")
        self.assertEqual(wm({"title": "SRE", "location": "Pune", "remote_type": "Remote"}), "remote")
        self.assertEqual(wm({"title": "SRE", "location": "Pune", "remote_type": "Hybrid"}), "hybrid")
        self.assertEqual(wm({"title": "SRE", "location": "Pune", "description": "This role is remote."}), "remote")
        self.assertEqual(wm({"title": "SRE", "location": "Pune", "description": "We run remote servers."}), "")
        self.assertEqual(wm({"title": "SRE", "location": "Pune", "description": "Work from home 1 day a week"}), "hybrid")
        self.assertEqual(wm({"title": "SRE", "location": "Pune", "description": "Work from home"}), "remote")
        self.assertEqual(wm({"title": "SRE", "location": "Pune"}), "")

    def test_html_has_work_mode_filter(self):
        page = w.render_html([{"company": "A", "title": "SRE", "location": "Remote, India", "posted": "", "req_id": "",
                               "time_type": "", "url": "", "keywords": ["k"], "in_title": True}], ["k"])
        self.assertIn('id="mode"', page)
        self.assertIn('"work_mode": "remote"', page)


class MainCli(unittest.TestCase):
    def run_main(self, *argv):
        async def fake_run(args):
            return [w.Job("Acme", "Careers", "DevOps Engineer", "Pune, India", "", "R1", "https://x/y",
                          keywords={"devops"}, external_path="/job/x")], []
        with tempfile.TemporaryDirectory() as d, mock.patch.object(w, "run", fake_run), \
                mock.patch.object(w.webbrowser, "open") as opened, \
                mock.patch.object(sys, "argv", ["workday_india_jobs.py", "-k", "devops", "-o", d, *argv]):
            w.main()
            return opened, d

    def test_open_flag_opens_the_report_in_the_browser(self):
        with mock.patch.object(w, "write_outputs", wraps=w.write_outputs) as write:
            opened, _ = self.run_main("--open")
        opened.assert_called_once()
        url = opened.call_args[0][0]
        self.assertTrue(url.startswith("file://") and url.endswith(".html"), url)
        self.assertIn(datetime.now().strftime("%Y-%m-%d"), url)
        write.assert_called_once()

    def test_without_open_flag_the_browser_is_not_started(self):
        opened, _ = self.run_main()
        opened.assert_not_called()

    def test_short_keyword_option_and_new_options_parse(self):
        captured = {}

        async def fake_run(args):
            captured.update(vars(args))
            return [], []
        with tempfile.TemporaryDirectory() as d, mock.patch.object(w, "run", fake_run), \
                mock.patch.object(sys, "argv", ["x", "-k", "a,b", "-o", d, "--rate", "3", "--retry-passes", "1",
                                                "--retry-wait", "5"]):
            w.main()
        self.assertEqual((captured["keywords"], captured["rate"], captured["retry_passes"], captured["retry_wait"]),
                         ("a,b", 3.0, 1, 5))
        self.assertIsNone(captured["csv"])           # default: the local workday.csv


if __name__ == "__main__":
    unittest.main()
