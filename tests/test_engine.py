"""Offline unit tests (no network). Run from the project folder:

    python3 -m unittest discover -s tests -v
"""
import csv
import io
import json
import re
import socket
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
from argparse import Namespace
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import jobs_engine as je  # noqa: E402

REAL_FINGERPRINT = je.workday_fingerprint


def setUpModule():   # the fake Workday sites of the main() tests must not be fingerprinted over the network
    patcher = mock.patch.object(je, "workday_fingerprint", lambda c, a: None)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


def args(**kw):
    base = dict(country="India", country_code="IN", keywords=["devops"], skills=["Docker", "Helm"],
                workers=2, max_per_term=40)
    base.update(kw)
    return Namespace(**base)


class TextHelpers(unittest.TestCase):
    def test_age_from_text(self):
        self.assertEqual(je.age_from_text("Posted Today"), 0)
        self.assertEqual(je.age_from_text("Posted Yesterday"), 1)
        self.assertEqual(je.age_from_text("Posted 3 Days Ago"), 3)
        self.assertEqual(je.age_from_text("Posted 30+ Days Ago"), 30)
        self.assertIsNone(je.age_from_text(""))
        self.assertIsNone(je.age_from_text(None))

    def test_age_from_iso(self):
        self.assertEqual(je.age_from_iso((date.today() - timedelta(days=5)).isoformat()), 5)
        self.assertEqual(je.age_from_iso(date.today().isoformat() + "T10:00:00Z"), 0)
        self.assertIsNone(je.age_from_iso("garbage"))
        self.assertIsNone(je.age_from_iso(None))

    def test_has_term_is_whole_word(self):
        self.assertTrue(je.has_term("We use Helm and Docker", "Helm"))
        self.assertFalse(je.has_term("an overwhelming workload", "Helm"))
        self.assertTrue(je.has_term("CI/CD pipelines", "CI/CD"))
        self.assertFalse(je.has_term(None, "Helm"))

    def test_strip_tags(self):
        self.assertEqual(je.strip_tags("<p>Hello&nbsp;<b>World</b></p>\n x"), "Hello World x")
        self.assertEqual(je.strip_tags(None), "")

    def test_clip(self):
        self.assertEqual(je.clip("abc", 5), "abc")
        self.assertEqual(je.clip("abcdef", 4), "abc…")


class Locations(unittest.TestCase):
    def test_loc_ok(self):
        a = args()
        self.assertTrue(je.loc_ok("Pune, Maharashtra", a))
        self.assertTrue(je.loc_ok("Remote - India", a))
        self.assertFalse(je.loc_ok("Indianapolis, IN, United States", a))
        self.assertFalse(je.loc_ok("Indiana, USA", a))
        self.assertFalse(je.loc_ok("London, UK", a))
        self.assertFalse(je.loc_ok("", a))

    def test_cities_of_normalises_aliases(self):
        a = args()
        self.assertEqual(je.cities_of("Bangalore, Karnataka", a), ["Bengaluru"])
        self.assertEqual(je.cities_of("Gurgaon / Noida", a), ["Gurugram", "Noida"])
        self.assertEqual(je.cities_of("London", a), [])
        self.assertEqual(je.cities_of("Pune", args(country="Germany")), [])


class Keywords(unittest.TestCase):
    def tearDown(self):
        je.set_title_words([])

    def test_nothing_is_built_in(self):
        for name in ("DEFAULT_KEYWORDS", "DEFAULT_SKILLS"):
            self.assertFalse(hasattr(je, name), name)
        self.assertIsNone(je.TITLE_RE)

    def test_split_list(self):
        self.assertEqual(je.split_list("sre, devops,,CI/CD ,"), ["sre", "devops", "CI/CD"])
        self.assertEqual(je.split_list(""), [])
        self.assertEqual(je.split_list(None), [])

    def test_title_words_whole_word_and_prefix(self):
        je.set_title_words(["sdet", "test*", "qa"])
        hit = lambda t: bool(je.TITLE_RE.search(t))  # noqa: E731
        self.assertTrue(hit("Senior SDET"))
        self.assertTrue(hit("Testing Lead"))
        self.assertTrue(hit("QA Engineer"))
        self.assertFalse(hit("Squad Lead"))       # 'qa' must be a whole word
        self.assertFalse(hit("Attestation Analyst"))  # prefix only at the start of a word
        je.set_title_words([])
        self.assertIsNone(je.TITLE_RE)

    def test_title_relevance_follows_keywords_and_title_words_only(self):
        mk = lambda title, term: je.make_job("A", "w", title, "Pune", "", 0, "u", 1, term)["relevance"]  # noqa: E731
        self.assertEqual(mk("Java Developer", "java"), "title")
        self.assertEqual(mk("Quality Lead", "java"), "description")
        je.set_title_words(["quality"])
        self.assertEqual(mk("Quality Lead", "java"), "title")


class WorkMode(unittest.TestCase):
    def mode(self, title="Engineer", location="Pune", text=""):
        return je.work_mode({"title": title, "location": location, "text": text})

    def test_remote_from_title_or_location(self):
        self.assertEqual(self.mode(location="Remote - India"), "remote")
        self.assertEqual(self.mode(title="Remote Java Developer"), "remote")
        self.assertEqual(self.mode(title="SRE (WFH)"), "remote")
        self.assertEqual(self.mode(location="Work from home, India"), "remote")

    def test_remote_from_explicit_description_phrases_only(self):
        self.assertEqual(self.mode(text="This is a fully remote position."), "remote")
        self.assertEqual(self.mode(text="You can work from home"), "remote")
        # partial work from home is hybrid, not remote (BlackRock boilerplate)
        self.assertEqual(self.mode(text="at least 4 days in the office per week, with the flexibility to "
                                        "work from home 1 day a week"), "hybrid")
        self.assertEqual(self.mode(text="You can work from home two days a week"), "hybrid")
        # ordinary use of the word must not flag an on-site job
        self.assertEqual(self.mode(text="Manage remote servers and work with remote teams"), "")

    def test_hybrid_and_onsite(self):
        self.assertEqual(self.mode(location="Pune (Hybrid)"), "hybrid")
        self.assertEqual(self.mode(text="Hybrid working model"), "hybrid")
        self.assertEqual(self.mode(), "")
        self.assertEqual(self.mode(location="Remote", text="hybrid"), "remote")  # remote wins


class JobRecords(unittest.TestCase):
    def setUp(self):
        je.set_title_words(["devops", "sre", "site reliab*", "platform eng*"])

    def tearDown(self):
        je.set_title_words([])

    def mk(self, title, url="https://x/1", term="devops"):
        return je.make_job("Acme", "workday", title, "Pune", "Today", 0, url, 7, term)

    def test_relevance(self):
        self.assertEqual(self.mk("Senior DevOps Engineer")["relevance"], "title")
        self.assertEqual(self.mk("Site Reliability Engineer")["relevance"], "title")
        self.assertEqual(self.mk("Platform Engineer")["relevance"], "title")
        self.assertEqual(self.mk("Accountant")["relevance"], "description")

    def test_merge_unions_keywords_and_upgrades_relevance(self):
        jobs = {}
        je.merge(jobs, self.mk("Accountant", term="kubernetes"))
        je.merge(jobs, self.mk("Accountant", term="devops"))
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs["https://x/1"]["matched"], {"kubernetes", "devops"})
        je.merge(jobs, self.mk("SRE Lead", term="sre"))  # same url, title-type match
        self.assertEqual(jobs["https://x/1"]["relevance"], "title")

    def test_merge_keeps_different_urls_apart(self):
        jobs = {}
        je.merge(jobs, self.mk("A", url="https://x/1"))
        je.merge(jobs, self.mk("B", url="https://x/2"))
        self.assertEqual(len(jobs), 2)

    def test_sort_key_title_first_then_newest(self):
        t_old = {"relevance": "title", "age_days": 9, "company": "A"}
        t_new = {"relevance": "title", "age_days": 1, "company": "B"}
        d_new = {"relevance": "description", "age_days": 0, "company": "C"}
        d_none = {"relevance": "description", "age_days": None, "company": "D"}
        self.assertEqual([j["company"] for j in sorted([d_none, d_new, t_old, t_new], key=je.sort_key)],
                         ["B", "A", "C", "D"])

    def test_add_skills_tags_and_promotes_title(self):
        j = self.mk("Docker Engineer")
        j["text"] = "Experience with Helm charts"
        plain = self.mk("Clerk", url="https://x/2")
        je.add_skills([j, plain], args())
        self.assertEqual(j["matched"], {"devops", "Docker", "Helm"})
        self.assertEqual(j["relevance"], "title")
        self.assertEqual(plain["matched"], {"devops"})

    def test_split_terms(self):
        a = args(keywords=[str(i) for i in range(10)])
        parts = je.split_terms(a, "workday", {})
        self.assertEqual(sorted(k for p in parts for k in p.keywords), sorted(a.keywords))
        self.assertEqual(len(parts), 4)
        self.assertEqual(je.split_terms(a, "greenhouse", {}), [a])
        self.assertEqual(je.split_terms(a, "eightfold", {"delay": 5}), [a])  # rate-limited: one run
        self.assertEqual(je.split_terms(args(keywords=["a", "b"]), "workday", {})[0].keywords, ["a", "b"])


class Workday(unittest.TestCase):
    GROUPS = [{"facetParameter": "locationMainGroup", "values": [
        {"facetParameter": "locations", "values": [
            {"descriptor": "India", "id": "abc123"}, {"descriptor": "Indiana", "id": "zzz"}]}]}]

    def test_find_country_facet(self):
        # the id belongs to the innermost group that holds the country value
        self.assertEqual(je.find_country_facet(self.GROUPS, "india"), ("locations", "abc123"))
        self.assertIsNone(je.find_country_facet(self.GROUPS, "Peru"))
        self.assertIsNone(je.find_country_facet(None, "India"))

    def test_fetch_workday_builds_jobs_and_skips_placeholders(self):
        calls = []

        def fake(url, body=None, headers=None, **kw):
            calls.append(body)
            if body["limit"] == 1:  # probe
                return {"facets": self.GROUPS}
            return {"total": 2, "jobPostings": [
                {"title": "DevOps Engineer", "externalPath": "/job/Pune/DevOps_R1",
                 "locationsText": "Pune", "postedOn": "Posted 2 Days Ago", "bulletFields": ["R1"]},
                {"bulletFields": ["placeholder"]}]}

        c = {"name": "Acme", "host": "acme.wd3.myworkdayjobs.com", "tenant": "acme", "site": "Ext"}
        with mock.patch.object(je, "http_json", fake):
            jobs = je.fetch_workday(c, args())
        self.assertEqual(len(jobs), 1)
        j = jobs[0]
        self.assertEqual(j["url"], "https://acme.wd3.myworkdayjobs.com/en-US/Ext/job/Pune/DevOps_R1")
        self.assertEqual((j["age_days"], j["job_id"], j["relevance"]), (2, "R1", "title"))
        self.assertEqual(calls[1]["appliedFacets"], {"locations": ["abc123"]})

    def test_fetch_ashby_keeps_india_postings_and_reads_country_from_address(self):
        rows = {"jobs": [
            {"id": "1", "title": "SRE", "location": "Bengaluru", "secondaryLocations": [],
             "publishedAt": "2026-12-01T00:00:00.000+00:00", "isListed": True,
             "jobUrl": "https://jobs.ashbyhq.com/acme/1", "descriptionPlain": "sre on call"},
            {"id": "2", "title": "SRE", "location": "Remote", "secondaryLocations": [],
             "address": {"postalAddress": {"addressCountry": "India"}}, "isListed": True,
             "descriptionPlain": "sre"},
            {"id": "3", "title": "SRE", "location": "Austin", "secondaryLocations": [{"location": "Pune"}],
             "isListed": True, "descriptionPlain": "sre"},
            {"id": "4", "title": "SRE", "location": "London", "secondaryLocations": [], "isListed": True,
             "descriptionPlain": "sre"},
            {"id": "5", "title": "SRE", "location": "Pune", "secondaryLocations": [], "isListed": False,
             "descriptionPlain": "sre"}]}
        with mock.patch.object(je, "http_json", lambda *a, **k: rows):
            jobs = je.fetch_ashby({"name": "Acme", "board": "acme"}, args(keywords=["sre"]))
        by_id = {j["job_id"]: j for j in jobs}
        self.assertEqual(sorted(by_id), ["1", "2", "3"])
        self.assertEqual(by_id["1"]["url"], "https://jobs.ashbyhq.com/acme/1")
        self.assertIn("India", by_id["2"]["location"])
        self.assertEqual(by_id["2"]["url"], "https://jobs.ashbyhq.com/acme/2")
        self.assertIn("Pune", by_id["3"]["location"])

    def test_fetch_radancy_reads_job_location_whatever_the_other_classes_are(self):
        def card(jid, loc_class, loc):
            return (f'<li><a href="/job/x/title-{jid}/1/{jid}" data-job-id="{jid}"><h2>Engineer {jid}</h2>'
                    f'<span class="{loc_class}">{loc}</span></a></li>')
        frag = "".join([card("1", "job-info job-location loc", "Bengaluru, Karnataka, India"),
                        card("2", "job-location 1", "Chennai, India"),
                        card("3", "job-location", "Pune, Maharashtra"),
                        card("4", "job-info job-location loc", "Johnston, Rhode Island")])
        with mock.patch.object(je, "http_json", lambda *a, **k: {"results": frag}), \
                mock.patch.object(je, "fill_posted", lambda jobs: jobs):
            jobs = je.fetch_radancy({"name": "Acme", "host": "jobs.acme.com", "path": "search-jobs"},
                                    args(keywords=["engineer"]))
        self.assertEqual(sorted(j["job_id"] for j in jobs), ["1", "2", "3"])

    def test_fetch_oracle_reads_past_max_per_term_until_postings_are_too_old(self):
        today = date.today().isoformat()
        old = (date.today() - timedelta(days=60)).isoformat()
        calls = []

        def fake(url, *a, **k):
            offset = int(re.search(r"offset%3D(\d+)", url).group(1))
            calls.append(offset)
            if offset < 100:  # recent jobs of other countries; India's job is the 90th hit of the world
                reqs = [{"Id": str(offset + i), "Title": "SRE", "PostedDate": today, "PrimaryLocation": "Austin, US",
                         "PrimaryLocationCountry": "US"} for i in range(25)]
                if offset == 75:
                    reqs[15].update(Id="in-1", PrimaryLocation="Pune, India", PrimaryLocationCountry="IN")
            else:  # older than max_age_days: nothing after this can be wanted
                reqs = [{"Id": str(offset + i), "Title": "SRE", "PostedDate": old, "PrimaryLocation": "Pune, India",
                         "PrimaryLocationCountry": "IN"} for i in range(25)]
            return {"items": [{"TotalJobsCount": 5000, "requisitionList": reqs}]}

        c = {"name": "Acme", "host": "x.fa.oraclecloud.com", "site": "CX_1"}
        with mock.patch.object(je, "http_json", fake):
            jobs = je.fetch_oracle(c, args(max_per_term=40, max_age_days=14))
        self.assertIn("in-1", [j["job_id"] for j in jobs])
        self.assertEqual(calls, [0, 25, 50, 75, 100])

    def test_fetch_workday_text_fallback_filters_non_india(self):
        def fake(url, body=None, headers=None, **kw):
            if body["limit"] == 1:
                return {"facets": []}
            return {"total": 2, "jobPostings": [
                {"title": "SRE", "externalPath": "/job/a_1", "locationsText": "Pune"},
                {"title": "SRE", "externalPath": "/job/b_2", "locationsText": "Denver, US"}]}

        c = {"name": "Acme", "host": "h.wd1.myworkdayjobs.com", "tenant": "t", "site": "S"}
        with mock.patch.object(je, "http_json", fake):
            jobs = je.fetch_workday(c, args())
        self.assertEqual([j["location"] for j in jobs], ["Pune"])

    def test_fetch_workday_filters_on_india_location_values_when_there_is_no_country_value(self):
        # FICO, Moog: the 'locations' facet has 'Bangalore, IN' but no 'India'; 'Indianapolis, IN' is not India
        applied = []

        def fake(url, body=None, headers=None, **kw):
            if body is None:   # the page of the "2 Locations" job
                return {"jobPostingInfo": {"location": "Bangalore, IN", "additionalLocations": ["Austin, US"]}}
            if body["limit"] == 1:
                return {"total": 90, "facets": [{"facetParameter": "locations", "values": [
                    {"descriptor": "Bangalore, IN", "id": "b1", "count": 7},
                    {"descriptor": "Indianapolis, IN", "id": "i1", "count": 3},
                    {"descriptor": "Denver, US", "id": "d1", "count": 9}]}]}
            applied.append(body["appliedFacets"])
            return {"total": 1, "jobPostings": [{"title": "SRE", "externalPath": "/job/a_1", "locationsText": "2 Locations"}]}

        c = {"name": "Acme", "host": "h.wd1.myworkdayjobs.com", "tenant": "t", "site": "S"}
        with mock.patch.object(je, "http_json", fake):
            jobs = je.fetch_workday(c, args())
        self.assertEqual(applied, [{"locations": ["b1"]}])   # the filter found the job: no text match as well
        self.assertEqual([j["location"] for j in jobs], ["2 Locations"])

    def test_text_match_reads_the_page_of_a_multi_location_job_and_keeps_it_when_one_place_is_india(self):
        rows = [{"title": "SRE", "externalPath": "/job/London/a_1", "locationsText": "2 Locations"},
                {"title": "SRE", "externalPath": "/job/London/b_2", "locationsText": "3 Locations"},
                {"title": "SRE", "externalPath": "/job/Paris/c_3", "locationsText": "Paris"}]
        pages = {"a_1": {"location": "London", "additionalLocations": ["Bengaluru, Karnataka"]},
                 "b_2": {"location": "London", "additionalLocations": ["Paris"], "country": {"descriptor": "France"}}}
        fetched = []

        def fake(url, body=None, headers=None, **kw):
            if body is None:
                fetched.append(url.rsplit("/", 1)[-1])
                return {"jobPostingInfo": pages[url.rsplit("/", 1)[-1]]}
            if body["limit"] == 1:
                return {"facets": []}
            return {"total": 3, "jobPostings": rows}
        c = {"name": "Acme", "host": "h.wd1.myworkdayjobs.com", "tenant": "t", "site": "S"}
        with mock.patch.object(je, "http_json", fake):
            jobs = je.fetch_workday(c, args(keywords=["sre", "devops"]))   # two keywords: one page read per job
        self.assertEqual([(j["url"].rsplit("/", 1)[-1], j["location"]) for j in jobs], [("a_1", "London; Bengaluru, Karnataka")])
        self.assertEqual(sorted(fetched), ["a_1", "b_2"])

    def test_codes_and_states_name_india(self):
        for text in ("IND HYDB 18-23 OB3", "IND-Gujarat-Surat", "Murthal, Haryana", "Faridabad"):
            self.assertTrue(je.loc_ok(text, args()), text)
        for text in ("Indianapolis, IN", "Indiana", "Delhi", "Industrial Park"):
            self.assertEqual(je.loc_ok(text, args()), text == "Delhi", text)

    def test_location_values_name_codes_and_states_and_use_the_hints(self):
        # Veralto "IND - Remote", Sandoz "Telangana (Sandoz)", Baker Hughes "IN-KAKINADA-VAKALAPUDI" (a location_hint)
        groups = [{"facetParameter": "locations", "values": [
            {"descriptor": "IND - Remote", "id": "r1", "count": 3}, {"descriptor": "Telangana (Sandoz)", "id": "t1", "count": 2},
            {"descriptor": "IN-KAKINADA-VAKALAPUDI", "id": "k1", "count": 1}, {"descriptor": "Denver, US", "id": "d1", "count": 9}]}]
        self.assertEqual(je.find_location_facets(groups, args()), ("locations", ["r1", "t1"], 5))
        self.assertEqual(je.find_location_facets(groups, args(), ["Kakinada"]), ("locations", ["r1", "t1", "k1"], 6))

    def test_a_top_level_location_group_is_preferred_to_a_nested_one(self):
        nested = {"descriptor": "Country", "facetParameter": "locationHierarchy1", "values": [
            {"descriptor": "Mumbai", "id": "n1", "count": 50}]}
        groups = [{"facetParameter": "locationMainGroup", "values": [nested]},
                  {"facetParameter": "locationHierarchy", "values": [{"descriptor": "Mumbai", "id": "t1", "count": 9}]}]
        self.assertEqual(je.find_location_facets(groups, args()), ("locationHierarchy", ["t1"], 9))
        self.assertEqual(je.find_location_facets(groups[:1], args()), ("locationHierarchy1", ["n1"], 50))

    def test_a_location_filter_that_selects_nothing_falls_back_to_a_text_match(self):
        postings = [{"title": "SRE", "externalPath": "/job/Pune/SRE_1", "locationsText": "Pune"},
                    {"title": "SRE", "externalPath": "/job/Denver/SRE_2", "locationsText": "Denver, US"}]
        calls = []

        def fake(url, body=None, headers=None, **kw):
            if body["limit"] == 1:
                return {"total": 90, "facets": [{"facetParameter": "locations", "values": [
                    {"descriptor": "Mumbai", "id": "m1", "count": 2}]}]}
            calls.append(body["appliedFacets"])
            return {"total": 0, "jobPostings": []} if body["appliedFacets"] else {"total": 2, "jobPostings": postings}
        c = {"name": "Acme", "host": "h.wd1.myworkdayjobs.com", "tenant": "t", "site": "S"}
        with mock.patch.object(je, "http_json", fake):
            jobs = je.fetch_workday(c, args(keywords=["sre"]))
            self.assertIsNotNone(REAL_FINGERPRINT(c, args()))   # a location filter is read like a country one
        self.assertEqual([j["location"] for j in jobs], ["Pune"])
        self.assertEqual(calls[:2], [{"locations": ["m1"]}, {}])

    def test_fetch_workday_skips_when_facet_count_is_zero(self):
        calls = []
        def fake(url, body=None, headers=None, **kw):
            calls.append(body)
            return {"facets": [{"facetParameter": "locationCountry", "values": [{"descriptor": "India", "id": "123", "count": 0}]}]}
        c = {"name": "Acme", "host": "h.wd1.myworkdayjobs.com", "tenant": "t", "site": "S"}
        with mock.patch.object(je, "http_json", fake):
            jobs = je.fetch_workday(c, args(keywords=["sre", "devops"]))
        self.assertEqual(jobs, [])
        self.assertEqual(len(calls), 1)  # only probe, no keyword calls

    def test_fetch_workday_includes_origin_and_referer_headers(self):
        calls = []
        def fake(url, body=None, headers=None, **kw):
            calls.append((url, headers))
            if len(calls) == 1:
                return {"facets": []}
            return {"total": 1, "jobPostings": [
                {"title": "SRE", "externalPath": "/job/1", "locationsText": "Bangalore", "postedOn": "Posted 1 Day Ago"},
            ]}
        c = {"name": "Acme", "host": "h.wd1.myworkdayjobs.com", "tenant": "t", "site": "S"}
        with mock.patch.object(je, "http_json", fake):
            jobs = je.fetch_workday(c, args(keywords=["sre"]))
        self.assertEqual(len(jobs), 1)
        self.assertEqual(calls[0][1]["Origin"], "https://h.wd1.myworkdayjobs.com")
        self.assertEqual(calls[0][1]["Referer"], "https://h.wd1.myworkdayjobs.com/en-US/S")


RSS = """<?xml version="1.0"?><rss><channel>
<item><title>Platform Engineer (Pune, IN)</title><link>https://h/job/Pune-Platform/123/?x=1</link>
<pubDate>Mon, 10 Nov 2025 00:00:00 GMT</pubDate><description>&lt;p&gt;Docker&lt;/p&gt;</description></item>
<item><title>Engineer (Berlin, DE)</title><link>https://h/job/Berlin/124/</link>
<pubDate>Mon, 10 Nov 2025 00:00:00 GMT</pubDate></item>
<item><title>No jobs currently available</title><link>https://h/</link></item>
<item><title>Ops (Festo SE & Co. KG, Bengaluru, IN)</title><link>https://h/job/B/125/</link>
<pubDate>Tue, 11 Nov 2025 00:00:00 GMT</pubDate></item>
</channel></rss>"""


class UnchangedSites(unittest.TestCase):
    """A Workday site whose India jobs did not change is not searched again: the state remembers its jobs."""

    CFG = {"workday": [{"name": "Acme", "host": "h", "tenant": "t", "site": "s"}]}

    def setUp(self):
        je.SITE_FPS.clear()
        self.addCleanup(je.SITE_FPS.clear)

    def run_main(self, d, fp, searches):
        def fetcher(c, a):
            searches.append(c["name"])
            return [je.make_job("Acme", "workday", "DevOps Engineer", "Pune", "2026-12-18", 2,
                                "https://x/acme/1", 1, "devops")]
        cfg = Path(d) / "c.json"
        cfg.write_text(json.dumps(self.CFG))
        argv = ["prog", "--config", str(cfg), "--output-dir", str(Path(d) / "out"), "--show-all",
                "--max-age-days", "3650", "--keywords", "devops", "--skills", "Docker"]
        je.SITE_FPS.clear()
        with mock.patch.object(sys, "argv", argv), mock.patch.dict(je.FETCHERS, {"workday": fetcher}), \
                mock.patch.object(je, "workday_fingerprint", lambda c, a: fp), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            je.main("Test", str(cfg), str(Path(d) / "out"))
        with open(next((Path(d) / "out").glob("*/jobs.csv"))) as f:
            return list(csv.DictReader(f))

    def test_unchanged_site_is_not_searched_again_but_keeps_its_jobs(self):
        searches = []
        with tempfile.TemporaryDirectory() as d:
            first = self.run_main(d, "1|1|/job/a", searches)
            second = self.run_main(d, "1|1|/job/a", searches)
            third = self.run_main(d, "2|2|/job/b,/job/a", searches)
        self.assertEqual(searches, ["Acme", "Acme"])   # runs 1 and 3 only
        self.assertEqual([r["url"] for r in second], [r["url"] for r in first])
        self.assertEqual(second[0]["matched"], first[0]["matched"])
        self.assertEqual(len(third), 1)

    def test_changed_keywords_or_unreadable_fingerprint_search_again(self):
        searches = []
        with tempfile.TemporaryDirectory() as d:
            self.run_main(d, None, searches)
            self.run_main(d, None, searches)
        self.assertEqual(searches, ["Acme", "Acme"])
        a, b = args(keywords=["devops"], skills=[], max_age_days=14, title_only=False, remote_only=False), \
            args(keywords=["sre"], skills=[], max_age_days=14, title_only=False, remote_only=False)
        self.assertNotEqual(je.scan_key(a), je.scan_key(b))

    def test_old_memory_is_searched_in_full(self):
        a = args(skills=[], max_age_days=14, title_only=False, remote_only=False)
        key = je.scan_key(a)
        c = {"name": "Acme", "host": "h", "tenant": "t", "site": "s"}
        job = {"company": "Acme", "url": "https://x/1", "matched": ["devops"], "posted": "2026-12-01"}
        stale = {"Acme": {"fp": "f", "key": key, "t": time.time() - 40 * 3600, "jobs": [job]}}
        fresh = {"Acme": {"fp": "f", "key": key, "t": time.time() - 3600, "jobs": [job]}}
        with mock.patch.object(je, "workday_fingerprint", lambda c, a: "f"):
            merged = {}
            self.assertEqual(je.reuse_unchanged_sites([("workday", c)], a, stale, merged), set())
            self.assertEqual(je.reuse_unchanged_sites([("workday", c)], a, fresh, merged), {"Acme"})
        self.assertEqual(merged["https://x/1"]["matched"], {"devops"})
        self.assertEqual(merged["https://x/1"]["age_days"], je.age_from_iso("2026-12-01"))

    def test_a_site_that_does_not_list_its_newest_jobs_first_is_never_reused(self):
        groups = [{"facetParameter": "locations", "values": [{"descriptor": "India", "id": "i", "count": 3}]}]

        def listing(days):
            def fake(url, body=None, headers=None, **k):
                if body["limit"] == 1:
                    return {"facets": groups, "total": 50}
                return {"total": 3, "jobPostings": [{"externalPath": f"/job/{d}", "postedOn": f"Posted {d} Days Ago"}
                                                    for d in days]}
            return fake
        c = {"name": "Acme", "host": "h", "tenant": "t", "site": "s"}
        with mock.patch.object(je, "http_json", listing([0, 3, 30])):
            self.assertEqual(REAL_FINGERPRINT(c, args()), "3|3|/job/0,/job/3,/job/30")
        with mock.patch.object(je, "http_json", listing([6, 21, 0])):   # a "Today" job after older ones
            self.assertIsNone(REAL_FINGERPRINT(c, args()))

    def test_fingerprint_changes_with_the_newest_jobs_and_is_zero_without_india_jobs(self):
        groups = [{"facetParameter": "locations", "values": [{"descriptor": "India", "id": "i", "count": 3}]}]

        def fake(url, body=None, headers=None, **k):
            if body["limit"] == 1:
                return {"facets": groups, "total": 50}
            return {"total": 3, "jobPostings": [{"externalPath": "/job/a"}, {"externalPath": "/job/b"}]}
        c = {"name": "Acme", "host": "h", "tenant": "t", "site": "s"}
        with mock.patch.object(je, "http_json", fake):
            self.assertEqual(REAL_FINGERPRINT(c, args()), "3|3|/job/a,/job/b")
        none = [{"facetParameter": "locations", "values": [{"descriptor": "India", "id": "i", "count": 0}]}]
        with mock.patch.object(je, "http_json", lambda *a, **k: {"facets": none, "total": 50}):
            self.assertEqual(REAL_FINGERPRINT(c, args()), "0")

    def test_a_failed_site_keeps_the_jobs_of_its_last_search(self):
        a = args(skills=[], max_age_days=14, title_only=False, remote_only=False)
        key, now = je.scan_key(a), time.time()
        posted = (date.today() - timedelta(days=2)).isoformat()
        old = (date.today() - timedelta(days=30)).isoformat()
        jobs = [{"company": "Acme", "url": f"https://x/{i}", "matched": ["devops"], "posted": p, "age_days": 99}
                for i, p in enumerate([posted, old])]
        memory = {n: {"fp": "f", "key": key, "t": now - 5 * 3600, "jobs": jobs} for n in ("Acme", "Gone", "Other")}
        memory["Stale"] = {"fp": "f", "key": key, "t": now - 49 * 3600, "jobs": jobs}
        memory["Other"]["key"] = "another scan"
        memory["Empty"] = {"fp": "f", "key": key, "t": now - 3600, "jobs": []}
        err = "HTTP Error 429: Too Many Requests"
        errors = {"Acme": err, "Stale": err, "Other": err, "Gone": "HTTP Error 404: Not Found", "New": err, "Empty": err}
        carried = je.carry_over_failed(errors, memory, key, 14, now)
        self.assertEqual([(j["url"], j["age_days"]) for j in carried], [("https://x/0", 2)])   # aged, 30-day-old job dropped
        self.assertEqual(carried[0]["matched"], {"devops"})
        self.assertIn("1 job(s) are from the last successful search, 5 h ago", errors["Acme"])
        self.assertTrue(errors["Acme"].startswith(err))
        self.assertEqual({n for n in errors if "last successful" in errors[n]}, {"Acme"})   # stale, other key, 404, no memory
        self.assertEqual(errors["Empty"], err)   # nothing to carry: the message is not changed
        self.assertEqual(set(errors), {"Acme", "Stale", "Other", "Gone", "New", "Empty"})   # all still listed as failed

    def test_failed_site_in_a_run_still_shows_its_jobs_and_is_listed(self):
        searches = []
        with tempfile.TemporaryDirectory() as d:
            first = self.run_main(d, "1|1|/job/a", searches)
            cfg = Path(d) / "c.json"
            argv = ["prog", "--config", str(cfg), "--output-dir", str(Path(d) / "out"), "--show-all",
                    "--max-age-days", "3650", "--keywords", "devops", "--skills", "Docker", "--retry-failed", "0"]

            def broken(c, a):
                raise urllib.error.HTTPError("https://x", 429, "Too Many Requests", {}, io.BytesIO(b""))
            je.SITE_FPS.clear()
            with mock.patch.object(sys, "argv", argv), mock.patch.dict(je.FETCHERS, {"workday": broken}), \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                je.main("Test", str(cfg), str(Path(d) / "out"))
            second = list(csv.DictReader(open(next((Path(d) / "out").glob("*/jobs.csv")))))
            html = (Path(d) / "out" / "latest.html").read_text(encoding="utf-8")
        self.assertEqual([r["url"] for r in second], [r["url"] for r in first])
        self.assertIn("last successful search", html)

    def test_shards_carry_fingerprints_to_the_merge(self):
        with tempfile.TemporaryDirectory() as d:
            je.SITE_FPS["Acme"] = {"fp": "x", "reused": False}
            je.dump_jobs(Path(d) / "0.json", [], 1, {})
            fps = {}
            je.load_shards(Path(d), fps=fps)
        self.assertEqual(fps, {"Acme": {"fp": "x", "reused": False}})


class ListingTask(unittest.TestCase):
    """Phenom / Eightfold / Jibe: a fuzzy keyword search must not hide a job whose title has the keyword."""
    KW = ["devops", "sre", "kubernetes", "terraform", "mlops", "ai engineer", "cloud engineer", "platform engineer"]

    def test_listing_sites_get_one_more_task_with_an_empty_search(self):
        chunks = je.split_terms(args(keywords=self.KW), "phenom", {"name": "X"})
        self.assertEqual([x.keywords for x in chunks][-1], [""])
        self.assertEqual(sorted(k for x in chunks[:-1] for k in x.keywords), sorted(self.KW))
        self.assertEqual(chunks[-1].listing_keywords, self.KW)
        self.assertFalse(any(hasattr(x, "listing_keywords") for x in chunks[:-1]))

    def test_other_sites_and_rate_limited_sites_get_no_listing_task(self):
        for kind, c in (("workday", {}), ("greenhouse", {}), ("eightfold", {"delay": 2})):
            chunks = je.split_terms(args(keywords=self.KW), kind, {"name": "X", **c})
            self.assertFalse(any(hasattr(x, "listing_keywords") for x in chunks), kind)
        self.assertEqual(len(je.split_terms(args(keywords=["devops"]), "phenom", {"name": "X"})), 2)  # search + listing

    def test_listing_keeps_only_jobs_with_a_keyword_and_tags_them(self):
        def fetcher(c, a):
            self.assertEqual(a.keywords, [""])
            return [je.make_job("X", "phenom", "Senior Manager-Infrastructure Operations-AI Engineer", "Pune", "", 4,
                                "https://x/1", 1, "", text="Runs the platform."),
                    je.make_job("X", "phenom", "Accountant", "Pune", "", 4, "https://x/2", 2, "",
                                text="We use Kubernetes for payroll."),
                    je.make_job("X", "phenom", "Receptionist", "Pune", "", 4, "https://x/3", 3, "", text="Welcome guests.")]
        with mock.patch.dict(je.FETCHERS, {"phenom": fetcher}):
            jobs = je.run_fetcher("phenom", {"name": "X"}, je.listing_task(args(keywords=self.KW)))
        by_url = {j["url"]: j for j in jobs}
        self.assertEqual(sorted(by_url), ["https://x/1", "https://x/2"])
        self.assertEqual(by_url["https://x/1"]["matched"], {"ai engineer"})
        self.assertEqual(by_url["https://x/1"]["relevance"], "title")
        self.assertEqual((by_url["https://x/2"]["matched"], by_url["https://x/2"]["relevance"]),
                         ({"kubernetes"}, "description"))

    def test_search_task_is_passed_through_unchanged(self):
        job = je.make_job("X", "phenom", "Receptionist", "Pune", "", 4, "https://x/3", 3, "devops")
        with mock.patch.dict(je.FETCHERS, {"phenom": lambda c, a: [job]}):
            self.assertEqual(je.run_fetcher("phenom", {"name": "X"}, args(keywords=["devops"])), [job])

    def test_main_reports_the_job_only_the_listing_finds(self):
        """The keyword search finds nothing, the listing finds the title match: it is in the report once."""
        def fetcher(c, a):
            if a.keywords == [""]:
                return [je.make_job("Allianz", "phenom", "AI Engineer (Agentic AI)", "Pune, India", "2026-12-17", 4,
                                    "https://x/ai", 1, "", text="")]
            return []
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "c.json"
            cfg.write_text(json.dumps({"phenom": [{"name": "Allianz", "host": "h", "sector": "fintech"}]}))
            argv = ["prog", "--config", str(cfg), "--output-dir", str(Path(d) / "out"), "--show-all",
                    "--max-age-days", "3650", "--keywords", ",".join(self.KW)]
            out = io.StringIO()
            with mock.patch.object(sys, "argv", argv), mock.patch.dict(je.FETCHERS, {"phenom": fetcher}), \
                    redirect_stdout(out), redirect_stderr(io.StringIO()):
                je.main("Test", str(cfg), str(Path(d) / "out"))
            with open(next((Path(d) / "out").glob("*/jobs.csv"))) as f:
                rows = list(csv.DictReader(f))
        self.assertEqual([(r["company"], r["title"], r["matched"]) for r in rows],
                         [("Allianz", "AI Engineer (Agentic AI)", "ai engineer")])


class SuccessFactorsRss(unittest.TestCase):
    def test_parses_filters_and_tolerates_bare_ampersand(self):
        with mock.patch.object(je, "http_get", lambda *a, **k: RSS.encode()):
            jobs = je.fetch_sf_rss({"name": "Acme", "host": "h"}, args())
        self.assertEqual(sorted(j["job_id"] for j in jobs), ["123", "125"])
        first = next(j for j in jobs if j["job_id"] == "123")
        self.assertEqual(first["title"], "Platform Engineer")
        self.assertEqual(first["url"], "https://h/job/Pune-Platform/123/")
        self.assertEqual(first["posted"], "2025-11-10")

    def test_phrase_keywords_are_quoted_and_a_full_page_is_repeated_per_city(self):
        urls = []

        def fake(url, *a, **k):
            urls.append(urllib.parse.unquote(url))
            n = 20 if "(devops) AND locationSearch:(India)" in urls[-1] else 0  # a full page: 20 items
            items = "".join(f"<item><title>Dev {i} (Pune, IN)</title><link>https://h/job/{i}/</link>"
                            f"<pubDate>Mon, 10 Nov 2025 00:00:00 GMT</pubDate></item>" for i in range(n))
            return f"<rss><channel>{items}</channel></rss>".encode()

        with mock.patch.object(je, "http_get", fake):
            je.fetch_sf_rss({"name": "Acme", "host": "h"}, args(keywords=["site reliability", "devops"]))
        queries = [u.split("keywords=")[1] for u in urls]
        self.assertIn('("site reliability") AND locationSearch:(India)', queries)
        self.assertEqual(sum("(site reliability)" in q for q in queries), 0)  # a short page is not repeated
        self.assertIn("(devops) AND locationSearch:(Hyderabad)", queries)


    def test_without_a_keyword_the_feed_lists_every_job_of_the_place(self):
        urls = []

        def fake(url, *a, **k):
            urls.append(urllib.parse.unquote(url).split("keywords=")[1])
            return RSS.encode()
        with mock.patch.object(je, "http_get", fake):
            jobs = je.fetch_sf_rss({"name": "Acme", "host": "h"}, args(keywords=[""]))
        self.assertEqual(urls[0], "locationSearch:(India)")   # "() AND locationSearch:(India)" matches nothing
        self.assertTrue(jobs)


class DEShaw(unittest.TestCase):
    PAGE = ('<title>Lead, Tech (Python Infra) | D. E. Shaw India</title>"jobLocations":[{"name":"Hyderabad"},'
            '{"name":"Gurugram"}] python infra')

    def test_the_india_site_is_read_from_its_own_host(self):
        urls = []

        def fake(url, *a, **k):
            urls.append(url)
            return '<a href="/careers/lead-tech-python-infra-7337">x</a>' if url.endswith("/careers") else self.PAGE
        with mock.patch.object(je, "http_text", fake):
            jobs = je.fetch_deshaw({"name": "D. E. Shaw", "host": "www.deshawindia.com"}, args(keywords=["python infra"]))
        self.assertEqual([j["url"] for j in jobs], ["https://www.deshawindia.com/careers/lead-tech-python-infra-7337"])
        self.assertTrue(all(u.startswith("https://www.deshawindia.com/") for u in urls))
        urls.clear()
        with mock.patch.object(je, "http_text", fake):   # without a host: the US site
            je.fetch_deshaw({"name": "D. E. Shaw"}, args(keywords=["python infra"]))
        self.assertTrue(all(u.startswith("https://www.deshaw.com/") for u in urls))

    def test_keywords_in_the_description_match_after_a_long_style_block(self):
        page = ('<title>Senior Software Engineer | D. E. Shaw India</title><style>' + "a{color:red}" * 3000 + '</style>'
                '<script>var x = "kubernetes";</script>"jobLocations":[{"name":"Hyderabad"}] runs Kubernetes clusters')
        fake = lambda url, *a, **k: ('<a href="/careers/senior-software-engineer-7378">x</a>'
                                     if url.endswith("/careers") else page)
        with mock.patch.object(je, "http_text", fake):
            jobs = je.fetch_deshaw({"name": "D. E. Shaw", "host": "www.deshawindia.com"}, args(keywords=["kubernetes"]))
        self.assertEqual([j["title"] for j in jobs], ["Senior Software Engineer"])


class PhenomJobUrl(unittest.TestCase):
    def test_the_locale_comes_from_the_id_tail(self):
        url = je.phenom_job_url
        self.assertEqual(url("careers.tdsynnex.com", "global/en", "TSQTSBUSR54192EXTERNALENUS"),
                         "https://careers.tdsynnex.com/us/en/job/TSQTSBUSR54192EXTERNALENUS")
        self.assertEqual(url("careers.breadfinancial.com", "global/en", "BFBBFDUSR1013592EXTERNALENIN"),
                         "https://careers.breadfinancial.com/in/en/job/BFBBFDUSR1013592EXTERNALENIN")
        self.assertEqual(url("careers.steris.com", "global/en", "SCZSCCUS57386EXTERNALFRFR"),
                         "https://careers.steris.com/fr/fr/job/SCZSCCUS57386EXTERNALFRFR")

    def test_ids_without_such_a_tail_use_the_configured_region(self):
        self.assertEqual(je.phenom_job_url("careers.allianz.com", "global/en", "AISAIPGB111000EXTERNALENGLOBAL"),
                         "https://careers.allianz.com/global/en/job/AISAIPGB111000EXTERNALENGLOBAL")
        self.assertEqual(je.phenom_job_url("careers.snowflake.com", "us/en", "SNCOUS5815EXTERNALENUS7297BAB6D5"),
                         "https://careers.snowflake.com/us/en/job/SNCOUS5815EXTERNALENUS7297BAB6D5")


class NewPlatforms(unittest.TestCase):
    def test_atlassian_reads_the_all_jobs_table_and_keeps_india(self):
        page = """<table><tr><th>Position</th><th>Location</th></tr>
            <tr><td><a href="/company/careers/details/26530">Senior SRE</a></td><td>Bengaluru or Remote</td></tr>
            <tr><td><a href="/company/careers/details/1">Senior SRE</a></td><td>Sydney or Remote</td></tr>
            <tr><td><a href="/company/careers/details/2">Account Executive</a></td><td>Bengaluru or Remote</td></tr></table>"""

        def fake(url, *a, **k):
            return page if url.endswith("all-jobs") else "<p>We run kubernetes</p>"
        with mock.patch.object(je, "http_text", fake):
            jobs = je.fetch_atlassian({"name": "Atlassian"}, args(keywords=["sre", "kubernetes"]))
        self.assertEqual([(j["job_id"], j["location"]) for j in jobs], [("26530", "Bengaluru or Remote"), ("2", "Bengaluru or Remote")])  # 2: found in its description

    def test_avature_keeps_india_and_reads_location_from_posting_when_list_has_none(self):
        listing = """<article class="article"><div class="article__header__text">
            <a href="https://x.avature.net/careers/JobDetail/SRE-1/1?b=SRE">SRE</a>
            <div class="article__header__text__subtitle"><span class="list-item-location">Pune, India</span>
            <span>Posted 02-Nov-2026</span></div></div></article>
            <article class="article"><div class="article__header__text">
            <a href="https://x.avature.net/careers/JobDetail/SRE-2/2">SRE</a>
            <div class="article__header__text__subtitle"><span class="list-item-location">Paris, France</span></div>
            </div></article>
            <article class="article"><div class="article__header__text">
            <a href="https://x.avature.net/careers/JobDetail/SRE-3/3">SRE</a></div></article>"""
        posting = "<p>Job Title SRE Country India City Bengaluru Date Posted 05-Nov-2026 Job Category Eng</p>"

        def fake(url, *a, **k):
            if "SearchJobs" in url:
                return listing if "jobOffset=0" in url else ""
            return posting
        with mock.patch.object(je, "http_text", fake):
            jobs = je.fetch_avature({"name": "X", "base": "https://x.avature.net/careers"}, args())
        self.assertEqual(sorted(j["job_id"] for j in jobs), ["1", "3"])
        self.assertEqual(next(j for j in jobs if j["job_id"] == "3")["location"], "Bengaluru, India")
        self.assertEqual(next(j for j in jobs if j["job_id"] == "1")["posted"], "2026-11-02")

    def test_avature_jobid_links_and_posted_since_dates(self):
        # Macquarie: '/JobDetail?jobId=N' (every posting would collapse into one without the query) and
        # 'Additional office locations <city> Job ID N Date 14-Oct-2026'; Siemens: 'Posted since 12-Oct-2026'
        listing = """<article class="article"><div class="article__header">
            <a href="https://x.avature.net/careers/JobDetail?jobId=11">Eng A</a></div></article>
            <article class="article"><div class="article__header">
            <a href="https://x.avature.net/careers/JobDetail?jobId=12">Eng B</a></div></article>"""
        pages = {"11": "<p>Additional office locations Hyderabad Job ID 11 Date 14-Oct-2026 Permanent</p>",
                 "12": "<p>Additional office locations Sydney Job ID 12 Date 15-Oct-2026 Permanent</p>"}

        def fake(url, *a, **k):
            if "SearchJobs" in url:
                return listing if "jobOffset=0" in url else ""
            return pages[url.rsplit("=", 1)[-1]]
        with mock.patch.object(je, "http_text", fake):
            jobs = je.fetch_avature({"name": "X", "base": "https://x.avature.net/careers"}, args())
        self.assertEqual([(j["job_id"], j["location"], j["posted"]) for j in jobs], [("11", "Hyderabad", "2026-10-14")])
        self.assertEqual(je.avature_date("Job ID 525375 Posted since 12-Oct-2026 Organization"), date(2026, 10, 12))

    def test_posting_date_is_read_when_the_list_has_none(self):
        # Tesco-style avature list without a date, iCIMS list without a date: the posting page has JSON-LD
        ld = '<script type="application/ld+json">{"datePosted": "2026-07-24T00:00:00+00:00"}</script>'
        listing = """<article class="article"><div class="article__header__text">
            <a href="https://x.avature.net/careers/JobDetail/SRE-1/1">SRE</a>
            <div class="article__header__text__subtitle"><span class="list-item-location">Pune, India</span>
            </div></div></article>"""
        with mock.patch.object(je, "http_text", lambda url, *a, **k: listing if "SearchJobs" in url and "jobOffset=0" in url
                               else "" if "SearchJobs" in url else ld):
            jobs = je.fetch_avature({"name": "X", "base": "https://x.avature.net/careers"}, args())
        self.assertEqual(jobs[0]["posted"], "2026-07-24")
        self.assertEqual(je.page_posted("<html></html>"), None)

        card = ('<li class="iCIMS_JobCardItem"><a href="https://h/jobs/9/sre/job?in_iframe=1">'
                '<h3>SRE</h3></a><span>Job Locations</span><span >IN-Pune</span></li>')
        with mock.patch.object(je, "http_text", lambda url, *a, **k: card if "search" in url else ld):
            jobs = je.fetch_icims({"name": "X", "hosts": ["h"]}, args())
        self.assertEqual((jobs[0]["posted"], jobs[0]["location"]), ("2026-07-24", "IN-Pune"))

    def test_avature_date_comes_from_the_rss_feed_when_pages_have_none(self):
        # EA: neither the list nor the posting page shows a date; the search's RSS feed has <pubDate>
        listing = """<article class="article"><div class="article__header__text">
            <a href="https://x.avature.net/en_US/careers/JobDetail/SRE-II/216650">SRE II</a>
            <div class="article__header__text__subtitle"><span class="list-item-location">Hyderabad, India</span>
            </div></div></article>
            <article class="article"><div class="article__header__text">
            <a href="https://x.avature.net/en_US/careers/JobDetail/Intern/216554">Intern</a>
            <div class="article__header__text__subtitle"><span class="list-item-location">Hyderabad, India</span>
            </div></div></article>"""
        feed = """<?xml version="1.0"?><rss><channel><link>https://x.avature.net/en_US/careers</link>
            <item><title>SRE II</title><link>https://x.avature.net/careers/JobDetail/SRE-II/216650</link>
            <pubDate>Mon, 23 Nov 2026 00:00:00 +0000</pubDate></item>
            <item><title>Other</title><link>https://x.avature.net/careers/JobDetail/Other/999</link>
            <pubDate>Fri, 20 Nov 2026 00:00:00 +0000</pubDate></item></channel></rss>"""

        def fake(url, *a, **k):
            if "/feed/" in url:
                return feed if "jobOffset=0" in url else "<rss><channel/></rss>"
            if "SearchJobs" in url:
                return listing if "jobOffset=0" in url else ""
            return "<p>no date here</p>"
        with mock.patch.object(je, "http_text", fake):
            jobs = {j["job_id"]: j for j in
                    je.fetch_avature({"name": "X", "base": "https://x.avature.net/en_US/careers"}, args())}
        self.assertEqual(jobs["216650"]["posted"], "2026-11-23")
        self.assertEqual(jobs["216650"]["age_days"], (date.today() - date(2026, 11, 23)).days)
        self.assertEqual(jobs["216554"]["posted"], "")  # not in the feed: stays undated, no crash

    def test_workday_start_date_fills_missing_posted_date_and_location(self):
        job = je.make_job("X", "workday", "SRE", "", "", None, "u", "1", "sre", detail="https://d")
        detail = {"jobPostingInfo": {"jobDescription": "k8s", "startDate": "2026-11-23", "location": "Pune, IN"}}
        with mock.patch.object(je, "http_json", lambda *a, **k: detail):
            je.add_skills([job], args())
        self.assertEqual((job["posted"], job["location"]), ("2026-11-23", "Pune, IN"))
        self.assertEqual(job["age_days"], (date.today() - date(2026, 11, 23)).days)

    def test_workday_detail_is_read_again_when_the_first_attempt_failed(self):
        # Nationwide, Rackspace: the list has no date; a detail page that failed under load is retried
        job = je.make_job("X", "workday", "SRE", "", "", None, "u", "1", "sre", detail="https://d")
        detail = {"jobPostingInfo": {"jobDescription": "k8s", "startDate": "2026-11-23"}}
        calls = []

        def fake(*a, **k):
            calls.append(1)
            if len(calls) == 1:
                raise OSError("timed out")
            return detail
        with mock.patch.object(je, "http_json", fake), mock.patch.object(je.time, "sleep", lambda s: None):
            je.add_skills([job], args())
        self.assertEqual((len(calls), job["posted"]), (2, "2026-11-23"))

    def test_workday_undated_job_is_read_again_although_the_state_remembers_it(self):
        job = je.make_job("X", "workday", "SRE", "", "", None, "u", "1", "sre", detail="https://d")
        detail = {"jobPostingInfo": {"jobDescription": "k8s", "startDate": "2026-11-23"}}
        state = {"u": {"kw": "", "wm": "onsite", "sk": []}}   # an earlier run saw it undated
        with mock.patch.object(je, "http_json", lambda *a, **k: detail):
            je.add_skills([job], args(skills=[]), state)
        self.assertEqual(job["posted"], "2026-11-23")

    def test_eightfold_uses_creation_date_when_posted_date_is_zero(self):
        # Infineon: postedTs is 0 for some jobs, creationTs is set
        pos = [{"id": 1, "name": "Staff SRE", "locations": ["Bangalore"], "postedTs": 0,
                "creationTs": 1778576443, "positionUrl": "/careers/job/1"}]
        with mock.patch.object(je, "eightfold_pcsx", lambda url, delay: {"data": {"count": 1, "positions": pos}}):
            jobs = je.fetch_eightfold({"name": "I", "host": "h", "domain": "d", "api": "pcsx"}, args(keywords=["sre"]))
        self.assertEqual(jobs[0]["posted"], date.fromtimestamp(1778576443).isoformat())

    def test_atlassian_date_comes_from_the_icims_posting(self):
        page = """<table><tr><td><a href="/company/careers/details/7">Senior SRE</a></td><td>Bengaluru or Remote</td></tr></table>"""
        icims = "https://careers-apac-atlassian.icims.com/jobs/7/senior-sre/job"
        ld = '<script type="application/ld+json">{"datePosted": "2026-12-01T00:00:00+00:00"}</script>'

        def fake(url, *a, **k):
            if url.endswith("all-jobs"):
                return page
            if "icims.com" in url:
                return ld if url.endswith("in_iframe=1") else ""
            return f'<a href="https://docs.google.com/forms?x={icims}?mode=apply">apply</a>'
        with mock.patch.object(je, "http_text", fake):
            jobs = je.fetch_atlassian({"name": "Atlassian"}, args(keywords=["sre"]))
        self.assertEqual((jobs[0]["posted"], jobs[0]["detail"], jobs[0]["url"]),
                         ("2026-12-01", "", "https://www.atlassian.com/company/careers/details/7"))

    def test_cornerstone_filters_on_country_code_and_builds_urls(self):
        page = '{"cloud":"https://eu.api.csod.com/","token":"tok"}'
        rows = {"data": {"totalCount": 1, "requisitions": [{
            "requisitionId": 7, "displayJobTitle": "Platform Engineer", "postingEffectiveDate": "11/12/2026",
            "locations": [{"city": "Pune", "state": "MH", "country": "IN"}], "externalDescription": "<b>k8s</b>"}]}}
        sent = {}

        def fake_json(url, body=None, headers=None, **k):
            sent.update(body=body, headers=headers)
            return rows
        with mock.patch.object(je, "http_text", lambda *a, **k: page), mock.patch.object(je, "http_json", fake_json):
            jobs = je.fetch_cornerstone({"name": "C", "host": "c.csod.com", "site": 3, "corp": "c"}, args())
        self.assertEqual(sent["body"]["countryCodes"], ["IN"])
        self.assertEqual(sent["headers"]["Authorization"], "Bearer tok")
        self.assertEqual(jobs[0]["url"], "https://c.csod.com/ux/ats/careersite/3/home/requisition/7?c=c")
        self.assertEqual(jobs[0]["location"], "Pune, MH, India")
        self.assertEqual(jobs[0]["posted"], "2026-11-12")

    def test_apple_skips_non_india_locations(self):
        rows = {"res": {"totalRecords": 2, "searchResults": [
            {"postingTitle": "SRE", "positionId": "1", "transformedPostingTitle": "sre", "reqId": "1-1",
             "postDateInGMT": "2026-11-20T00:00:00Z", "locations": [{"name": "Hyderabad", "countryName": "India"}]},
            {"postingTitle": "SRE", "positionId": "2", "transformedPostingTitle": "sre", "reqId": "2-1",
             "postDateInGMT": "2026-11-20T00:00:00Z", "locations": [{"name": "Austin", "countryName": "United States"}]}]}}
        with mock.patch.object(je, "http_json", lambda *a, **k: rows):
            jobs = je.fetch_apple({"name": "Apple"}, args())
        self.assertEqual([j["job_id"] for j in jobs], ["1-1"])
        self.assertEqual(jobs[0]["location"], "Hyderabad, India")

    def test_sap_reads_embedded_job_list_and_matches_title_and_team(self):
        page = ('{\\"jobs\\":[{\\"id\\":\\"7\\",\\"title\\":\\"Platform Engineer\\",\\"url\\":\\"/en/jobs/7/pe/\\",'
                '\\"score\\":1.5,\\"teams\\":\\"Engineering\\",\\"locations\\":\\"Bangalore, India\\",'
                '\\"displayDate\\":\\"2026-11-20T01:00:00.000Z\\"},{\\"id\\":\\"8\\",\\"title\\":\\"Sales Lead\\",'
                '\\"url\\":\\"/en/jobs/8/sl/\\",\\"score\\":1.1,\\"teams\\":\\"Sales\\",'
                '\\"locations\\":\\"Pune, India\\",\\"displayDate\\":\\"2026-11-19T01:00:00.000Z\\"}]}')
        pages = iter([page, ""])
        with mock.patch.object(je, "http_text", lambda *a, **k: next(pages)):
            jobs = je.fetch_sap({"name": "SAP"}, args(keywords=["engineer"]))
        self.assertEqual([j["job_id"] for j in jobs], ["7"])
        self.assertEqual(jobs[0]["url"], "https://jobs.sap.com/en/jobs/7/pe/")
        self.assertEqual(jobs[0]["posted"], "2026-11-20")


class PostingDates(unittest.TestCase):
    def test_fill_posted_reads_the_job_page_only_for_undated_jobs(self):
        page = '<script type="application/ld+json">{"datePosted":"2026-11-10","title":"x"}</script>'
        dated = je.make_job("A", "meta", "T", "Pune", "2026-11-20", 4, "https://x/dated", 1, "sre")
        undated = je.make_job("A", "meta", "T", "Pune", "", None, "https://x/undated?lang=en", 2, "sre")
        broken = je.make_job("A", "meta", "T", "Pune", "", None, "https://x/broken", 3, "sre")

        def fake(url, headers=None, **kw):
            if "broken" in url:
                raise urllib.error.URLError("down")
            return page
        with mock.patch.object(je, "http_text", side_effect=fake) as m:
            je.fill_posted([dated, undated, broken], "in_iframe=1")
        self.assertEqual(m.call_count, 2)  # the dated job is not fetched
        self.assertEqual((undated["posted"], undated["age_days"]),
                         ("2026-11-10", (date.today() - date(2026, 11, 10)).days))
        self.assertIn("https://x/undated?lang=en&in_iframe=1", [c.args[0] for c in m.call_args_list])
        self.assertEqual((dated["posted"], broken["posted"], broken["age_days"]), ("2026-11-20", "", None))

    def test_goldman_uses_created_date(self):
        res = {"data": {"roleSearch": {"totalCount": 1, "items": [
            {"roleId": "1_GS_PROFESSIONAL", "jobTitle": "Engineer", "createdDate": "2026-11-20T09:50:31.5Z",
             "locations": [{"city": "Bengaluru", "state": "KA", "country": "India"}]}]}}}
        a = args(keywords=["sre"], max_per_term=20)
        with mock.patch.object(je, "http_json", return_value=res):
            jobs = je.fetch_goldman({"name": "Goldman Sachs"}, a)
        self.assertEqual(jobs[0]["posted"], "2026-11-20")
        self.assertEqual(jobs[0]["age_days"], (date.today() - date(2026, 11, 20)).days)

    def test_phenom_date_field_overrides_refresh_stamped_posted_date(self):
        # Orange: postedDate is the index refresh time (today for every job); dateCreated is the real date
        res = {"refineSearch": {"totalHits": 1, "data": {"jobs": [
            {"title": "Engineer", "location": "Bangalore", "country": "India", "jobSeqNo": "S1", "reqId": "R1",
             "postedDate": date.today().isoformat() + "T02:36:14.000+0000",
             "dateCreated": "2026-10-21T06:26:18.053+0000"}]}}}
        a = args(keywords=["sre"], max_per_term=20)
        base = {"name": "Orange", "host": "orange.jobs"}
        with mock.patch.object(je, "http_json", return_value=res):
            default = je.fetch_phenom(base, a)
            fixed = je.fetch_phenom({**base, "date_field": "dateCreated"}, a)
        self.assertEqual(default[0]["posted"], date.today().isoformat())
        self.assertEqual(fixed[0]["posted"], "2026-10-21")

    def test_coveo_reads_token_from_page_and_posted_date_from_epoch_ms(self):
        page = ('<input type="hidden" id="organizationId" value="org1" />'
                '<input type="hidden" id="accessToken" value="tok" />'
                '<input type="hidden" id="searchHub" value="Hub" />'
                '<input type="hidden" id="searchsource" value="Src - Prod" />')
        ms = int(datetime(2026, 11, 20, 12).timestamp() * 1000)
        res = {"totalCount": 2, "results": [
            {"title": "SRE Engineer", "clickUri": "https://careers.x.com/jobdescription.aspx?id=EF1-en_US 1",
             "raw": {"jobposteddate": str(ms), "city": "Pune", "description": "<![CDATA[ Kubernetes ]]>"}},
            {"title": "Cook", "clickUri": "https://careers.x.com/jobdescription.aspx?id=EF2-en_US",
             "raw": {"jobposteddate": str(ms), "city": "Pune"}}]}
        seen = []

        def fake(url, body=None, headers=None, **k):
            seen.append((url, body, headers))
            return res
        a = args(keywords=["sre"], max_per_term=20)
        with mock.patch.object(je, "http_text", lambda *x, **k: page), mock.patch.object(je, "http_json", fake):
            jobs = je.fetch_coveo({"name": "SLB", "page": "https://careers.x.com/jobs"}, a)
        self.assertEqual(seen[0][0], "https://org1.org.coveo.com/rest/search/v2")
        self.assertEqual(seen[0][2], {"Authorization": "Bearer tok"})
        self.assertEqual(seen[0][1]["cq"], '@source=="Src - Prod"')
        self.assertEqual(len(jobs), 1)
        self.assertEqual((jobs[0]["posted"], jobs[0]["location"]), ("2026-11-20", "Pune, India"))
        self.assertEqual(jobs[0]["url"], "https://careers.x.com/jobdescription.aspx?id=EF1-en_US")

    def test_connectid_uses_created_at_and_builds_slug_url(self):
        job = {"job_posting_title": "SRE / Platform Engineer (Cloud)", "job_requisition_id": "R-1",
               "cities": "Mumbai", "countries": "India", "created_at": "2026-09-15T07:03:50.733Z",
               "start_date": "2026-09-01T00:00:00.000Z", "job_overview": "<p>Kubernetes</p>"}

        def fake(url, body=None, headers=None, **k):
            if url.endswith("/token"):
                return {"token": "T"}
            self.assertEqual(headers["Authorization"], "Bearer T")
            self.assertEqual(body["location_paths"], ["India"])
            return {"jobs": [job], "meta": {"totalPages": 1}}
        a = args(keywords=["sre"], max_per_term=20)
        cfg = {"name": "AtkinsRéalis", "site": "https://careers.x.com", "api": "https://api.x.com/api/jobs"}
        with mock.patch.object(je, "http_json", fake):
            jobs = je.fetch_connectid(cfg, a)
        self.assertEqual(jobs[0]["posted"], "2026-09-15")
        self.assertEqual(jobs[0]["url"], "https://careers.x.com/en/jobs/sre-platform-engineer-cloud-r-1")
        self.assertEqual(jobs[0]["location"], "Mumbai, India")

    def test_avature_folder_reads_cards_and_filters_country(self):
        def card(title, loc, ref, posted):
            return (f'<article class="article article--result"><a href="https://j.x/en_US/jobs/FolderDetail/{title}/{ref}">'
                    f'{title}</a><p class="article__header__text__location"> {loc} </p>'
                    f'<span><strong>Date Posted:</strong> {posted}</span>'
                    f'<p class="article__header__text__description">Kubernetes work</p></article>')
        page = card("SRE", "Pune, India", 11, "19-Nov-2026") + card("SRE-DE", "Berlin, Germany", 12, "19-Nov-2026")
        calls = []

        def fake(url, *a, **k):
            calls.append(url)
            return page if "folderOffset=0" in url else ""
        with mock.patch.object(je, "http_text", fake):
            jobs = je.fetch_avature_folder({"name": "Siemens Energy", "base": "https://j.x/en_US/jobs"},
                                           args(keywords=["sre"], max_per_term=40))
        self.assertEqual([(j["title"], j["posted"], j["job_id"]) for j in jobs], [("SRE", "2026-11-19", "11")])
        self.assertIn("/Jobs/sre%20India?listFilterMode=1", calls[0])

    def test_relative_workday_age_is_shown_as_a_date(self):
        def fetcher(c, a):
            return [je.make_job(c["name"], "workday", "DevOps", "Pune", "6 Days Ago", 6, f"https://x/{c['name']}", 1,
                                "devops")]
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "c.json"
            cfg.write_text(json.dumps({"workday": [{"name": "W", "host": "h", "tenant": "t", "site": "s"}]}))
            argv = ["prog", "--config", str(cfg), "--output-dir", str(Path(d) / "out"), "--show-all",
                    "--keywords", "devops"]
            with mock.patch.object(sys, "argv", argv), mock.patch.dict(je.FETCHERS, {"workday": fetcher}), \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                je.main("Test", str(cfg), str(Path(d) / "out"))
            with open(next((Path(d) / "out").glob("*/jobs.csv"))) as f:
                row = next(csv.DictReader(f))
            self.assertEqual(row["posted"], (date.today() - timedelta(days=6)).isoformat())


class HttpGet(unittest.TestCase):
    def http_error(self, code, headers=None):
        e = urllib.error.HTTPError("https://x", code, "err", headers or {}, io.BytesIO(b"body"))
        e.close = mock.Mock(wraps=e.close)
        return e

    def test_closes_http_errors_so_sockets_do_not_leak(self):
        e = self.http_error(404)
        with mock.patch("urllib.request.urlopen", side_effect=e):
            with self.assertRaises(urllib.error.HTTPError):
                je.http_get("https://x")
        e.close.assert_called()

    def test_retries_server_errors_then_succeeds(self):
        errs = [self.http_error(521), self.http_error(521)]
        ok = mock.MagicMock()
        ok.__enter__.return_value.read.return_value = b"fine"
        ok.__enter__.return_value.geturl.return_value = "https://x"
        with mock.patch("urllib.request.urlopen", side_effect=errs + [ok]), \
                mock.patch.object(je.time, "sleep"):
            self.assertEqual(je.http_get("https://x"), b"fine")
        for e in errs:
            e.close.assert_called()

    def test_no_retry_on_404(self):
        with mock.patch("urllib.request.urlopen", side_effect=self.http_error(404)) as m:
            with self.assertRaises(urllib.error.HTTPError):
                je.http_get("https://x")
        self.assertEqual(m.call_count, 1)

    def test_maintenance_redirect_fails_fast_with_a_clear_message(self):
        resp = mock.MagicMock()
        resp.__enter__.return_value = resp
        resp.geturl.return_value = "https://community.workday.com/maintenance-page"
        with mock.patch("urllib.request.urlopen", return_value=resp) as m:
            with self.assertRaises(je.SiteDown) as cm:
                je.http_get("https://visa.wd5.myworkdayjobs.com/wday/cxs/visa/Jobs/jobs")
        self.assertEqual(m.call_count, 1)  # no retries
        self.assertIn("maintenance", str(cm.exception))

    def test_normal_redirect_is_not_an_outage(self):
        resp = mock.MagicMock()
        resp.__enter__.return_value = resp
        resp.geturl.return_value = "https://example.com/new-location"
        resp.read.return_value = b"ok"
        with mock.patch("urllib.request.urlopen", return_value=resp):
            self.assertEqual(je.http_get("https://example.com/old"), b"ok")

    def test_gives_up_after_retries(self):
        with mock.patch("urllib.request.urlopen", side_effect=self.http_error(503)) as m, \
                mock.patch.object(je.time, "sleep"):
            with self.assertRaises(urllib.error.HTTPError):
                je.http_get("https://x", retries=3)
        self.assertEqual(m.call_count, 3)


    def test_a_cloudflare_challenge_is_retried_alone_and_does_not_pause_the_host(self):
        je._domain_gate_until.clear()
        je._host_429s.clear()
        url = "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/s/jobs"
        challenge = lambda: self.http_error(429, {"cf-mitigated": "challenge"})
        ok = mock.MagicMock()
        ok.__enter__.return_value.read.return_value = b"fine"
        ok.__enter__.return_value.geturl.return_value = url
        sleeps = []
        with mock.patch("urllib.request.urlopen", side_effect=[challenge() for _ in range(5)] + [ok]) as m, \
                mock.patch.object(je.time, "sleep", sleeps.append):
            self.assertEqual(je.http_get(url), b"fine")   # more than the 3 attempts of an ordinary error
        self.assertEqual(m.call_count, 6)
        self.assertTrue(all(2.0 <= x <= 5.0 for x in sleeps) and len(sleeps) == 5)   # short, random, per request
        self.assertEqual(je._domain_gate_until, {})   # no pause of the other threads
        self.assertEqual(je._host_429s, {})
        with mock.patch("urllib.request.urlopen", side_effect=[challenge() for _ in range(9)]) as m, \
                mock.patch.object(je.time, "sleep"):
            with self.assertRaises(urllib.error.HTTPError):
                je.http_get(url)
        self.assertEqual(m.call_count, je.CHALLENGE_TRIES)
        with mock.patch("urllib.request.urlopen", side_effect=[challenge()]) as m, mock.patch.object(je.time, "sleep"):
            with self.assertRaises(urllib.error.HTTPError):
                je.http_get(url, retries=1)   # a caller that handles the 429 itself keeps its single attempt
        self.assertEqual(m.call_count, 1)

    def test_a_plain_429_still_pauses_the_host(self):
        je._domain_gate_until.clear()
        je._host_429s.clear()
        self.addCleanup(je._domain_gate_until.clear)
        self.addCleanup(je._host_429s.clear)
        e = lambda: self.http_error(429, {"Retry-After": "30"})
        with mock.patch("urllib.request.urlopen", side_effect=[e(), e(), e()]) as m, \
                mock.patch.object(je.time, "sleep") as sl:
            with self.assertRaises(urllib.error.HTTPError):
                je.http_get("https://rate.example.com/x")
        self.assertEqual(m.call_count, 3)
        sl.assert_any_call(30.0)
        self.assertIn("rate.example.com", je._domain_gate_until)


class DirectApply(unittest.TestCase):
    CARD = ('''<li class="list-item" ><a href="/jobs/view/{slug}/{place}/{jid}" title="{title}"><span>{title}</span></a>
      <div class="companyLocation">{loc}</div><li id="desktop_desc">snippet</li>
      <span class="date"><span id="posted_dt_span"></span> {posted}</span></li>''')

    def cards(self, *jobs):
        return {"jobs_html": "<ul>" + "".join(self.CARD.format(slug="s", place="p", **j) for j in jobs) + "</ul>",
                "data": {"total_jobs": len(jobs)}}

    def run_fetcher(self, results, details):
        seen = []

        def fake_json(url, headers=None, **k):
            seen.append((url, headers))
            return results[urllib.parse.unquote(url.split("/search/")[1].split("/")[0])[2:]]
        with mock.patch.object(je, "http_json", fake_json), \
                mock.patch.object(je, "http_text", lambda url, **k: details[url.rsplit("/", 1)[1]]):
            jobs = je.fetch_directapply({"name": "Echo", "host": "echo.directapply.one"},
                                        args(keywords=["devops", "site reliability"]))
        return jobs, seen

    def test_keeps_india_jobs_whose_page_has_the_keyword(self):
        india = {"title": "DevOps Engineer", "loc": "Bengaluru, KA, IN", "posted": "2026-12-15", "jid": "a1"}
        fuzzy = {"title": "Field Technician", "loc": "Pune, MH, IN", "posted": "2026-12-15", "jid": "b2"}
        us = {"title": "DevOps Lead", "loc": "Denver, CO, US", "posted": "2026-12-15", "jid": "c3"}
        results = {"devops": self.cards(india, us), "site reliability": self.cards(fuzzy, india)}
        details = {"a1": "Full job description: you run kubernetes and site reliability",
                   "b2": "Full job description: climb poles"}   # found by 'reliability' alone: not a match
        jobs, seen = self.run_fetcher(results, details)
        self.assertEqual([(j["title"], j["location"], sorted(j["matched"])) for j in jobs],
                         [("DevOps Engineer", "Bengaluru, KA, IN", ["devops", "site reliability"])])
        self.assertEqual(jobs[0]["posted"], "2026-12-15")
        self.assertEqual(jobs[0]["url"], "https://echo.directapply.one/jobs/view/s/p/a1")
        self.assertEqual(seen[1][0], "https://echo.directapply.one/jobs/search/q-site%20reliability/")
        self.assertEqual(seen[0][1], {"X-Requested-With": "XMLHttpRequest"})

    def test_reads_every_page_up_to_the_total(self):
        pages = {1: self.cards(*[{"title": f"DevOps {i}", "loc": "Pune, IN", "posted": "2026-12-15", "jid": f"j{i}"}
                                 for i in range(10)]),
                 2: self.cards({"title": "DevOps 10", "loc": "Pune, IN", "posted": "2026-12-15", "jid": "j10"})}
        pages[1]["data"]["total_jobs"] = 11
        urls = []

        def fake_json(url, headers=None, **k):
            urls.append(url)
            return pages[2 if "/page-2/" in url else 1]
        with mock.patch.object(je, "http_json", fake_json), mock.patch.object(je, "http_text", lambda u, **k: ""):
            jobs = je.fetch_directapply({"name": "Echo", "host": "h"}, args(keywords=["devops"]))
        self.assertEqual(len(jobs), 11)
        self.assertEqual(urls, ["https://h/jobs/search/q-devops/", "https://h/jobs/search/q-devops/page-2/"])


class BofaOutage(unittest.TestCase):
    def run_fetcher(self, answers):
        urls = []

        def fake(url, **k):
            urls.append(url)
            return answers["all" if "getAllJobs" in url else "india"]
        with mock.patch.object(je, "http_json", fake):
            return je.fetch_bofa({"name": "Bank of America"}, args(keywords=["devops"])), urls

    def test_empty_search_backend_is_an_error_not_no_jobs(self):
        with mock.patch.object(je, "http_json", lambda url, **k: {"jobsList": [], "totalMatches": 0}):
            with self.assertRaises(RuntimeError) as cm:
                je.fetch_bofa({"name": "Bank of America"}, args(keywords=["devops"]))
        self.assertIn("search backend is down", str(cm.exception))

    def test_no_india_jobs_while_the_site_lists_others_is_a_normal_empty_result(self):
        jobs, urls = self.run_fetcher({"india": {"jobsList": [], "totalMatches": 0},
                                       "all": {"jobsList": [{}], "totalMatches": 5000}})
        self.assertEqual(jobs, [])
        self.assertEqual(len(urls), 2)   # the extra request is made only when the India search is empty


class WpAjax(unittest.TestCase):
    ROW = "<tr><td><a href='https://v.in/career-inner-page/{id}/'>{id}</a></td><td><a href='#'>{title}</a></td><td>{loc}</td></tr>"

    def run_fetcher(self, rows, pages, keywords=("sre", "kubernetes")):
        table = "<table>" + "".join(self.ROW.format(**r) for r in rows) + "</table>"
        sent = []

        def fake_get(url, data=None, *x, **k):
            sent.append((url, data))
            return table.encode()
        with mock.patch.object(je, "http_get", fake_get), \
                mock.patch.object(je, "http_text", lambda url, **k: pages[url.rstrip("/").rsplit("/", 1)[1]]):
            jobs = je.fetch_wp_ajax({"name": "Voya India", "site": "https://v.in/", "action": "fetch_job_listings"},
                                    args(keywords=list(keywords)))
        return jobs, sent

    def test_keeps_india_jobs_whose_page_has_the_keyword(self):
        rows = [{"id": "1", "title": "Platform Engineer", "loc": "India"},
                {"id": "2", "title": "Accountant", "loc": "India"},
                {"id": "3", "title": "SRE Lead", "loc": "Denver, USA"}]
        pages = {"1": "<script>x</script>You run Kubernetes clusters", "2": "Books and ledgers", "3": "SRE"}
        jobs, sent = self.run_fetcher(rows, pages)
        self.assertEqual([(j["title"], j["location"], j["url"], sorted(j["matched"])) for j in jobs],
                         [("Platform Engineer", "India", "https://v.in/career-inner-page/1/", ["kubernetes"])])
        self.assertFalse(jobs[0]["posted"])
        self.assertEqual(sent[0][0], "https://v.in/wp-admin/admin-ajax.php")
        self.assertIn(b"action=fetch_job_listings", sent[0][1])

    def test_keyword_in_title_alone_is_enough(self):
        jobs, _ = self.run_fetcher([{"id": "9", "title": "SRE Manager", "loc": "India"}], {"9": "nothing relevant"})
        self.assertEqual([j["title"] for j in jobs], ["SRE Manager"])


class Algolia33(unittest.TestCase):
    PAGE = ('<script>\nwindow.AG_ID    = "APP1";\nwindow.AG_KEY   = "KEY1";\n'
            'window.AG_INDEX = {"default":"prod__idx"};\nwindow.PLACES_ID = "";\n</script>')

    def run_fetcher(self, hits, keywords=("devops",)):
        sent = []

        def fake_json(url, body=None, headers=None, **k):
            sent.append((url, json.loads(body), headers))
            return {"hits": hits, "nbPages": 1}
        with mock.patch.object(je, "http_text", lambda url, **k: self.PAGE), \
                mock.patch.object(je, "http_json", fake_json):
            jobs = je.fetch_algolia33({"name": "MSCI", "site": "https://c.example.com"}, args(keywords=list(keywords)))
        return jobs, sent

    def hit(self, **k):
        return {"objectID": "o1", "ats_requisition_id": "2026-1", "title": "Engineer", "country": "India",
                "town_city_country": "Pune | India", "jd_url": "/job/tech/pune/engineer/2026-1",
                "description": "You run devops pipelines", "qualifications": "", "about_company": "", **k}

    def test_keeps_india_jobs_with_the_keyword_and_reads_the_keys_from_the_page(self):
        jobs, sent = self.run_fetcher([self.hit(),
                                       self.hit(objectID="o2", ats_requisition_id="2026-2", country="Hungary",
                                                town_city_country="Budapest | Hungary"),
                                       self.hit(objectID="o3", ats_requisition_id="2026-3", description="Books")])
        self.assertEqual([(j["title"], j["location"], j["url"], j["job_id"]) for j in jobs],
                         [("Engineer", "Pune, India", "https://c.example.com/job/tech/pune/engineer/2026-1", "2026-1")])
        self.assertEqual(sent[0][0], "https://APP1-dsn.algolia.net/1/indexes/prod__idx/query")
        self.assertEqual(sent[0][2]["X-Algolia-API-Key"], "KEY1")

    def test_a_page_without_the_search_keys_is_an_error(self):
        with mock.patch.object(je, "http_text", lambda url, **k: "<html>holding page</html>"):
            with self.assertRaises(RuntimeError):
                je.fetch_algolia33({"name": "MSCI", "site": "https://c.example.com"}, args(keywords=["devops"]))


class Pinpoint(unittest.TestCase):
    def post(self, title, name, city, text="", **k):
        return {"id": title, "title": title, "url": f"https://j.example.com/en/postings/{title}",
                "description": text, "key_responsibilities": "", "skills_knowledge_expertise": "",
                "job": {"requisition_id": "R-" + title}, "location": {"name": name, "city": city, "province": None}, **k}

    def run_fetcher(self, posts, keywords=("devops",)):
        with mock.patch.object(je, "http_json", lambda url, *x, **k: {"data": posts}):
            return je.fetch_pinpoint({"name": "Align", "host": "j.example.com"}, args(keywords=list(keywords)))

    def test_keeps_india_jobs_with_the_keyword_and_not_indiana(self):
        jobs = self.run_fetcher([
            self.post("a", "APAC-India-Mumbai", "Mumbai", "<p>You run devops</p>"),
            self.post("b", "US-Indiana-Field based", "Remote", "devops"),
            self.post("c", "APAC-Japan-Tokyo", "Tokyo", "devops"),
            self.post("d", "APAC-India-Field based", "Remote", "accounting only"),
            self.post("e", "APAC-India-Field based", "Remote", "devops")])
        self.assertEqual([(j["title"], j["location"], j["job_id"]) for j in jobs],
                         [("a", "Mumbai, India", "R-a"), ("e", "India", "R-e")])
        self.assertEqual(jobs[0]["url"], "https://j.example.com/en/postings/a")
        self.assertFalse(jobs[0]["posted"])


class JibeGone(unittest.TestCase):
    def test_a_site_that_serves_a_web_page_instead_of_json_says_so(self):
        page = b"<html><head><title>Careers Update | Gallagher</title></head><body>unavailable</body></html>"
        with mock.patch.object(je, "http_get", lambda *a, **k: page):
            with self.assertRaises(RuntimeError) as cm:
                je.fetch_jibe({"name": "Gallagher", "host": "jobs.ajg.com"}, args(keywords=["devops"]))
        self.assertIn("does not serve its job list", str(cm.exception))
        self.assertIn("Careers Update | Gallagher", str(cm.exception))
        self.assertNotIn("Expecting value", str(cm.exception))
        with mock.patch.object(je, "http_get", lambda *a, **k: b"\n\n  "):
            with self.assertRaises(RuntimeError) as cm:
                je.jibe_json("https://x/api/jobs")
        self.assertIn("not JSON", str(cm.exception))

    def test_a_server_that_does_not_answer_is_called_unreachable_and_an_http_error_is_not(self):
        def timeout(*a, **k):
            raise urllib.error.URLError(socket.timeout("timed out"))

        def forbidden(*a, **k):
            raise urllib.error.HTTPError("https://x", 403, "Forbidden", {}, None)
        with mock.patch.object(je, "http_get", timeout):
            with self.assertRaises(RuntimeError) as cm:
                je.jibe_json("https://x/api/jobs")
        self.assertIn("Jibe career site unreachable", str(cm.exception))
        with mock.patch.object(je, "http_get", forbidden):
            with self.assertRaises(urllib.error.HTTPError):
                je.jibe_json("https://x/api/jobs")


class RateLimitedEightfold(unittest.TestCase):
    def test_one_combined_search_and_keywords_read_from_titles(self):
        calls = []

        def fake(url, delay):
            calls.append(urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["query"][0])
            pos = [{"id": 1, "name": "Senior SRE", "locations": ["Bengaluru, India"], "postedTs": 0,
                    "canonicalPositionUrl": "https://ms/1"},
                   {"id": 2, "name": "Cloud Architect", "locations": ["Pune, India"], "postedTs": 0,
                    "canonicalPositionUrl": "https://ms/2"}]
            return {"data": {"count": 2, "positions": pos}}

        c = {"name": "Microsoft", "host": "h", "domain": "d", "api": "pcsx", "delay": 5}
        a = args(keywords=["sre", "devops", "forward deployed engineer"])
        with mock.patch.object(je, "eightfold_pcsx", side_effect=fake):
            jobs = je.fetch_eightfold(c, a)
        self.assertEqual(calls, ['sre OR devops OR "forward deployed engineer"'])
        by_url = {j["url"]: j for j in jobs}
        self.assertEqual(by_url["https://ms/1"]["matched"], {"sre"})
        self.assertEqual(by_url["https://ms/1"]["relevance"], "title")
        self.assertEqual(by_url["https://ms/2"]["matched"], {je.UNION_TERM})

    def _apply_api(self, detail_ok=True):
        t_create = int(datetime(2026, 12, 1, 12).timestamp())
        creation = int(datetime(2026, 10, 5, 12).timestamp())
        pos = [{"id": 7, "name": "SRE", "locations": ["Pune, India"], "t_create": t_create,
                "creationTs": creation, "canonicalPositionUrl": "https://h/7"}]

        def fake(url, *x, **k):
            if "/jobs/7" in url:
                if not detail_ok:
                    raise OSError("boom")
                return {"custom_JD": {"data_fields": {"postingStartDate": ["14 December 2026"]}}}
            return {"count": 1, "positions": pos}
        return fake

    def test_date_field_names_another_field_of_the_search_result(self):
        c = {"name": "Worley", "host": "h", "domain": "d", "date_field": "creationTs"}
        with mock.patch.object(je, "http_json", side_effect=self._apply_api()):
            jobs = je.fetch_eightfold(c, args(keywords=["sre"]))
        self.assertEqual(jobs[0]["posted"], "2026-10-05")

    def test_detail_date_reads_the_date_the_job_page_shows(self):
        c = {"name": "HSBC", "host": "h", "domain": "d", "detail_date": "postingStartDate"}
        with mock.patch.object(je, "http_json", side_effect=self._apply_api()):
            jobs = je.fetch_eightfold(c, args(keywords=["sre"]))
        self.assertEqual(jobs[0]["posted"], "2026-12-14")

    def test_detail_date_falls_back_to_list_date_when_detail_fails(self):
        c = {"name": "HSBC", "host": "h", "domain": "d", "detail_date": "postingStartDate"}
        with mock.patch.object(je, "http_json", side_effect=self._apply_api(detail_ok=False)):
            jobs = je.fetch_eightfold(c, args(keywords=["sre"]))
        self.assertEqual(jobs[0]["posted"], "2026-12-01")


class Pacing(unittest.TestCase):
    def test_requests_to_one_host_are_spaced_apart_even_from_parallel_threads(self):
        je._pace_next.clear()
        sleeps = []
        with mock.patch.object(je.time, "sleep", side_effect=sleeps.append), \
                mock.patch.object(je.time, "monotonic", return_value=100.0):
            for _ in range(4):
                je.pace("host-a", 5)
            je.pace("host-b", 5)  # another host is not delayed
        self.assertEqual(sleeps, [5.0, 10.0, 15.0])

    def test_no_delay_configured_means_no_pacing(self):
        je._pace_next.clear()
        with mock.patch.object(je.time, "sleep") as s:
            je.pace("host-a", 0)
        s.assert_not_called()

    def test_root_domain(self):
        self.assertEqual(je.root_domain("adobe.wd5.myworkdayjobs.com"), "myworkdayjobs.com")
        self.assertEqual(je.root_domain("https://cisco.wd5.myworkdayjobs.com/path"), "myworkdayjobs.com")
        self.assertEqual(je.root_domain("eightfold.ai"), "eightfold.ai")

    def test_429_pauses_only_the_host_and_slows_the_domain(self):
        je._domain_gate_until.clear()
        je._host_429s.clear()
        je._domain_buckets.clear()
        url = "https://adobe.wd5.myworkdayjobs.com/jobs"
        self.assertEqual(je.report_domain_429(url, retry_after="15"), 15.0)
        self.assertGreater(je._domain_gate_until["adobe.wd5.myworkdayjobs.com"], 0)
        self.assertNotIn("nvidia.wd5.myworkdayjobs.com", je._domain_gate_until)   # other tenants go on
        self.assertNotIn("myworkdayjobs.com", je._domain_gate_until)
        bucket = je._domain_buckets["myworkdayjobs.com"]
        self.assertLess(bucket.rate, bucket.max_rate)
        # no Retry-After: 12 s, doubling with every 429 in a row, at most 60 s; a success starts over
        je._host_429s.clear()
        self.assertEqual([je.report_domain_429(url) for _ in range(5)], [12.0, 24.0, 48.0, 60.0, 60.0])
        je.report_domain_success(url)
        self.assertEqual(je.report_domain_429(url), 12.0)
        for _ in range(30):
            je.report_domain_429(url)
        self.assertGreaterEqual(bucket.rate, bucket.MIN_RATE)
        je._domain_gate_until.clear()
        je._host_429s.clear()
        je._domain_buckets.clear()


class Outputs(unittest.TestCase):
    def test_state_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "s.json"
            self.assertEqual(je.load_state(p), {})
            p.write_text("{not json")
            self.assertEqual(je.load_state(p), {})
            p.write_text('{"u": {"first_seen": "2026-01-01"}}')
            self.assertEqual(je.load_state(p)["u"]["first_seen"], "2026-01-01")

    def test_write_outputs_adds_sector_column_only_when_tagged(self):
        job = je.make_job("Acme", "workday", "SRE", "Pune", "Today", 0, "https://x/1", 1, "sre")
        job["first_seen"] = "2026-01-01"
        with tempfile.TemporaryDirectory() as d:
            je.write_outputs(Path(d) / "a", [job], [])
            with open(Path(d) / "a" / "jobs.csv") as f:
                plain = next(csv.reader(f))
            self.assertNotIn("sector", plain)
            je.write_outputs(Path(d) / "b", [{**job, "sector": "fintech"}],
                             [{"name": "M", "platform": "p", "url": "https://m"}], "All")
            with open(Path(d) / "b" / "jobs.csv") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(rows[0]["sector"], "fintech")
            md = (Path(d) / "b" / "jobs.md").read_text()
            self.assertIn("[SRE](https://x/1)", md)
            self.assertIn("M (p): https://m", md)

    def test_print_table_aligns_columns(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            je.print_table(["#", "Name"], [[1, "a"], [22, "long name"]])
        lines = buf.getvalue().splitlines()
        self.assertEqual(len({len(x) for x in lines}), 1)


class MainRun(unittest.TestCase):
    """End-to-end run of main() with fake fetchers: retry of failed sites, failure reporting."""

    def run_main(self, fetcher, extra=()):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "c.json"
            cfg.write_text(json.dumps({"workday": [
                {"name": "Good", "host": "h", "tenant": "t", "site": "s", "sector": "fintech"},
                {"name": "Flaky", "host": "h", "tenant": "t", "site": "s", "sector": "energy"}]}))
            argv = ["prog", "--config", str(cfg), "--output-dir", str(Path(d) / "out"),
                    "--show-all", "--retry-wait", "0", "--keywords", "devops", "--skills", "Docker",
                    *extra]
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(sys, "argv", argv), \
                    mock.patch.dict(je.FETCHERS, {"workday": fetcher}), \
                    redirect_stdout(out), redirect_stderr(err):
                je.main("Test", str(cfg), str(Path(d) / "out"))
            html = (Path(d) / "out" / "latest.html").read_text(encoding="utf-8")
            with open(next((Path(d) / "out").glob("*/jobs.csv"))) as f:
                rows = list(csv.DictReader(f))
            return out.getvalue(), err.getvalue(), html, rows

    @staticmethod
    def job(name):
        return je.make_job(name, "workday", "DevOps Engineer", "Pune", "Today", 0,
                           f"https://x/{name}", 1, "devops")

    def test_failed_site_is_retried_and_recovers(self):
        seen = {"Flaky": 0}

        def fetcher(c, a):
            if c["name"] == "Flaky":
                seen["Flaky"] += 1
                if seen["Flaky"] == 1:
                    raise RuntimeError("HTTP Error 521")
            return [self.job(c["name"])]

        out, err, _html, rows = self.run_main(fetcher)
        self.assertIn("2 sites scanned, 0 failed, 2 matching", out)
        self.assertIn("retrying", err)
        self.assertEqual(sorted(r["company"] for r in rows), ["Flaky", "Good"])
        self.assertEqual({r["company"]: r["sector"] for r in rows}, {"Flaky": "energy", "Good": "fintech"})

    def test_remote_only_keeps_remote_jobs_and_tags_work_mode(self):
        def fetcher(c, a):
            loc = "Remote - India" if c["name"] == "Good" else "Pune"
            return [je.make_job(c["name"], "workday", "DevOps Engineer", loc, "Today", 0,
                                f"https://x/{c['name']}", 1, "devops")]

        out, _err, html, rows = self.run_main(fetcher, ["--remote-only"])
        self.assertEqual([(r["company"], r["work_mode"]) for r in rows], [("Good", "remote")])
        self.assertIn('id="mode"', html)
        self.assertIn('id="reset"', html)
        self.assertIn('<option value="today"', html)  # "Today" lives in the age dropdown ...
        self.assertNotIn('id="onlynew"', html)        # ... not in a separate checkbox

    def test_work_mode_column_without_remote_only(self):
        def fetcher(c, a):
            loc = "Pune (Hybrid)" if c["name"] == "Good" else "Pune"
            return [je.make_job(c["name"], "workday", "DevOps Engineer", loc, "Today", 0,
                                f"https://x/{c['name']}", 1, "devops")]

        _out, _err, _html, rows = self.run_main(fetcher)
        self.assertEqual({r["company"]: r["work_mode"] for r in rows}, {"Good": "hybrid", "Flaky": ""})

    def test_shards_are_dumped_and_merged_into_one_report(self):
        def fetcher(c, a):
            if c["name"] == "Flaky":
                raise RuntimeError("HTTP Error 521")
            return [self.job(c["name"])]

        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "c.json"
            cfg.write_text(json.dumps({"workday": [
                {"name": "Good", "host": "h", "tenant": "t", "site": "s", "sector": "fintech"},
                {"name": "Flaky", "host": "h", "tenant": "t", "site": "s", "sector": "energy"},
                {"name": "Third", "host": "h", "tenant": "t", "site": "s", "sector": "energy"}]}))
            base = ["prog", "--config", str(cfg), "--output-dir", str(Path(d) / "out"), "--show-all",
                    "--retry-failed", "0", "--keywords", "devops", "--skills", "Docker"]
            for argv in (base + ["--shard", "0/2", "--dump-jobs", f"{d}/shards/0.json"],
                         base + ["--shard", "1/2", "--dump-jobs", f"{d}/shards/1.json"]):
                with mock.patch.object(sys, "argv", argv), mock.patch.dict(je.FETCHERS, {"workday": fetcher}), \
                        redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    je.main("Test", str(cfg), str(Path(d) / "out"))
            self.assertFalse((Path(d) / "out").exists())  # a shard writes neither state nor report
            out = io.StringIO()
            with mock.patch.object(sys, "argv", base + ["--merge-jobs", f"{d}/shards"]), \
                    mock.patch.dict(je.FETCHERS, {"workday": lambda c, a: self.fail("merge must not scrape")}), \
                    redirect_stdout(out), redirect_stderr(io.StringIO()):
                je.main("Test", str(cfg), str(Path(d) / "out"))
            with open(next((Path(d) / "out").glob("*/jobs.csv"))) as f:
                rows = list(csv.DictReader(f))
        self.assertIn("3 sites scanned, 1 failed, 2 matching", out.getvalue())
        self.assertEqual(sorted(r["company"] for r in rows), ["Good", "Third"])
        self.assertEqual({r["company"]: r["sector"] for r in rows}, {"Good": "fintech", "Third": "energy"})

    def run_shards(self, d, cfg, runs, fetcher):
        """Run main once per argv of `runs` (each a list of flags); return the output of the last one."""
        out = io.StringIO()
        for argv in runs:
            out = io.StringIO()
            with mock.patch.object(sys, "argv", ["prog", "--config", str(cfg), "--output-dir", str(Path(d) / "out"),
                                                 "--show-all", "--retry-failed", "0", "--keywords", "devops"] + argv), \
                    mock.patch.dict(je.FETCHERS, {"workday": fetcher}), \
                    redirect_stdout(out), redirect_stderr(io.StringIO()):
                je.main("Test", str(cfg), str(Path(d) / "out"))
        return out.getvalue()

    def rescue_cfg(self, d):
        cfg = Path(d) / "c.json"
        cfg.write_text(json.dumps({"workday": [
            {"name": n, "host": "h", "tenant": "t", "site": "s"} for n in ("A", "B", "C", "D")]}))
        return cfg

    def test_rescue_scans_failed_sites_again_and_replaces_their_error(self):
        calls = {"B": 0}

        def fetcher(c, a):
            if c["name"] == "B" and calls["B"] == 0:   # first pass: rate limited; the rescue runner gets through
                calls["B"] += 1
                raise RuntimeError("HTTP Error 429")
            if c["name"] == "C":
                raise RuntimeError("HTTP Error 404")   # permanent: a rescue cannot change it
            return [self.job(c["name"])]

        with tempfile.TemporaryDirectory() as d:
            cfg = self.rescue_cfg(d)
            sh = f"{d}/shards"
            out = self.run_shards(d, cfg, [["--shard", "0/2", "--dump-jobs", f"{sh}/0.json"],
                                           ["--shard", "1/2", "--dump-jobs", f"{sh}/1.json"],
                                           ["--rescue", sh, "--dump-jobs", f"{sh}/rescue-0.json"],
                                           ["--merge-jobs", sh]], fetcher)
            rescue = json.loads((Path(d) / "shards" / "rescue-0.json").read_text())
            with open(next((Path(d) / "out").glob("*/jobs.csv"))) as f:
                rows = list(csv.DictReader(f))
        self.assertEqual(rescue["rescued"], ["B"])   # only the temporary failure, not the 404
        self.assertEqual(sorted(r["company"] for r in rows), ["A", "B", "D"])
        self.assertIn("4 sites scanned, 1 failed, 3 matching", out)
        self.assertEqual(calls["B"], 1)

    def test_rescue_with_nothing_to_rescue_writes_an_empty_result(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = self.rescue_cfg(d)
            sh = f"{d}/shards"
            self.run_shards(d, cfg, [["--dump-jobs", f"{sh}/0.json"],
                                     ["--rescue", sh, "--shard", "3/4", "--dump-jobs", f"{sh}/rescue-3.json"]],
                            lambda c, a: [self.job(c["name"])])
            rescue = json.loads((Path(d) / "shards" / "rescue-3.json").read_text())
        self.assertEqual((rescue["rescued"], rescue["jobs"], rescue["errors"]), ([], [], {}))

    def test_count_rescue_prints_the_number_of_sites_and_scans_nothing(self):
        calls = {"n": 0}

        def fetcher(c, a):
            calls["n"] += 1
            if c["name"] in ("B", "D"):
                raise RuntimeError("HTTP Error 429")
            if c["name"] == "C":
                raise RuntimeError("HTTP Error 404")   # permanent: not counted
            return [self.job(c["name"])]

        with tempfile.TemporaryDirectory() as d:
            cfg = self.rescue_cfg(d)
            sh = f"{d}/shards"
            self.run_shards(d, cfg, [["--dump-jobs", f"{sh}/0.json"]], fetcher)
            scanned = calls["n"]
            out = self.run_shards(d, cfg, [["--rescue", sh, "--count-rescue"]], fetcher)
        self.assertEqual(out.strip(), "2")
        self.assertEqual(calls["n"], scanned)   # counting does not scan

    def test_time_budget_leaves_the_unscanned_sites_to_the_rescue(self):
        def fetcher(c, a):
            if c["name"] == "A":
                time.sleep(0.2)   # longer than the budget: the sites after it are not started
            return [self.job(c["name"])]

        with tempfile.TemporaryDirectory() as d:
            cfg = self.rescue_cfg(d)
            sh = f"{d}/shards"
            self.run_shards(d, cfg, [["--workers", "1", "--time-budget", "0.001", "--retry-failed", "2",
                                      "--retry-wait", "0", "--dump-jobs", f"{sh}/0.json"]], fetcher)
            first = json.loads((Path(d) / "shards" / "0.json").read_text())
            out = self.run_shards(d, cfg, [["--rescue", sh, "--count-rescue"]], fetcher)
            self.run_shards(d, cfg, [["--rescue", sh, "--dump-jobs", f"{sh}/rescue-0.json"],
                                     ["--merge-jobs", sh]], fetcher)
        self.assertEqual(sorted(first["errors"]), ["B", "C", "D"])
        self.assertEqual(first["errors"]["B"], je.BUDGET_EXCEEDED)
        self.assertEqual(out.strip(), "3")

    def test_missing_shard_file_is_rescued_instead_of_stopping_the_report(self):
        def fetcher(c, a):
            return [self.job(c["name"])]

        with tempfile.TemporaryDirectory() as d:
            cfg = self.rescue_cfg(d)
            sh = f"{d}/shards"
            # shard 1/2 (B, D) crashed: it has no 1.json
            out = self.run_shards(d, cfg, [["--shard", "0/2", "--dump-jobs", f"{sh}/0.json"],
                                           ["--merge-jobs", sh, "--expect-shards", "2"]], fetcher)
            self.assertIn("4 sites scanned, 2 failed, 2 matching", out)
            out = self.run_shards(d, cfg, [["--rescue", sh, "--expect-shards", "2", "--dump-jobs", f"{sh}/rescue-0.json"],
                                           ["--merge-jobs", sh, "--expect-shards", "2"]], fetcher)
        self.assertIn("4 sites scanned, 0 failed, 4 matching", out)

    def test_descriptions_of_known_jobs_are_not_fetched_again(self):
        calls = []

        def http(url, *a, **k):
            calls.append(url)
            return {"jobPostingInfo": {"jobDescription": "We run Docker. Remote work from home.",
                                       "startDate": "2026-11-20"}}

        def fetcher(c, a):
            return [je.make_job(c["name"], "workday", "DevOps Engineer", "", "", None,
                                f"https://x/{c['name']}", 1, "devops", detail=f"https://x/d/{c['name']}")]

        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "c.json"
            cfg.write_text(json.dumps({"workday": [
                {"name": "Good", "host": "h", "tenant": "t", "site": "s"}]}))
            argv = ["prog", "--config", str(cfg), "--output-dir", str(Path(d) / "out"), "--show-all",
                    "--max-age-days", "3650", "--keywords", "devops", "--skills", "Docker"]
            results = []
            for _ in range(2):
                with mock.patch.object(sys, "argv", argv), mock.patch.dict(je.FETCHERS, {"workday": fetcher}), \
                        mock.patch.object(je, "http_json", http), \
                        redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    je.main("Test", str(cfg), str(Path(d) / "out"))
                with open(next((Path(d) / "out").glob("*/jobs.csv"))) as f:
                    results.append(list(csv.DictReader(f))[0])
        # second run reads skills, work mode and date from the state (the other calls fingerprint the site)
        self.assertEqual([u for u in calls if "/d/" in u], ["https://x/d/Good"])
        self.assertEqual({k: results[0][k] for k in ("matched", "work_mode", "posted")},
                         {k: results[1][k] for k in ("matched", "work_mode", "posted")})
        self.assertEqual((results[1]["work_mode"], results[1]["posted"]), ("remote", "2026-11-20"))
        self.assertIn("Docker", results[1]["matched"])

    def test_persistent_failure_is_reported(self):
        def fetcher(c, a):
            if c["name"] == "Flaky":
                raise RuntimeError("HTTP Error 521")
            return [self.job(c["name"])]

        out, err, html, rows = self.run_main(fetcher, ["--retry-failed", "0"])
        self.assertIn("2 sites scanned, 1 failed, 1 matching", out)
        self.assertIn("Failed (1): Flaky", out)
        self.assertIn("[error] Flaky: HTTP Error 521", err)
        self.assertIn("Flaky", html)
        self.assertEqual([r["company"] for r in rows], ["Good"])


class KeywordsRequired(unittest.TestCase):
    def run_main(self, argv, tty=False):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "c.json"
            cfg.write_text(json.dumps({"workday": [{"name": "Good", "host": "h", "tenant": "t", "site": "s"}]}))
            seen = []

            def fetcher(c, a):
                seen.append(list(a.keywords))
                return []

            full = ["prog", "--config", str(cfg), "--output-dir", str(Path(d) / "out"), *argv]
            with mock.patch.object(sys, "argv", full), mock.patch.dict(je.FETCHERS, {"workday": fetcher}), \
                    mock.patch.object(sys.stdin, "isatty", return_value=tty), \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                je.main("T", str(cfg), str(Path(d) / "out"))
            return seen

    def test_non_interactive_run_without_keywords_stops(self):
        with self.assertRaises(SystemExit) as cm:
            self.run_main([])
        self.assertEqual(cm.exception.code, 2)

    def test_terminal_run_asks_for_keywords(self):
        with mock.patch("builtins.input", return_value="java, testing"):
            seen = self.run_main([], tty=True)
        self.assertEqual(seen, [["java", "testing"]])

    def test_keywords_come_from_the_command_line_unchanged(self):
        seen = self.run_main(["--keywords", "sre,devops,kubernetes,mlops"])
        self.assertEqual(seen, [["sre", "devops", "kubernetes", "mlops"]])


class Configs(unittest.TestCase):
    """Every sectors/*/companies.json must be loadable by the engine."""

    @classmethod
    def setUpClass(cls):
        cls.files = sorted((BASE / "sectors").glob("*/companies.json"))
        cls.data = {f.parent.name: json.loads(f.read_text(encoding="utf-8")) for f in cls.files}

    def test_there_are_sector_configs(self):
        self.assertGreater(len(self.files), 10)

    def test_kinds_known_and_entries_named(self):
        for sector, cfg in self.data.items():
            for kind, items in cfg.items():
                self.assertTrue(kind in je.FETCHERS or kind == "manual", f"{sector}: unknown ATS '{kind}'")
                for c in items:
                    self.assertTrue(c.get("name"), f"{sector}/{kind}: entry without name")

    def test_required_fields_per_ats(self):
        need = {"workday": ("host", "tenant", "site"), "oracle": ("host", "site"), "sf_rss": ("host",),
                "greenhouse": ("board",), "smartrecruiters": ("company_id",), "lever": ("company_id",),
                "ashby": ("board",), "jibe": ("host",), "eightfold": ("host", "domain"), "radancy": ("host", "path"),
                "phenom": ("host", "lang", "page_id", "region"), "avature": ("base",),
                "cornerstone": ("host", "site", "corp"), "taleo": ("host",), "coveo": ("page",),
                "connectid": ("site", "api"), "avature_folder": ("base",), "manual": ("platform", "url")}
        for sector, cfg in self.data.items():
            for kind, items in cfg.items():
                for c in items:
                    for f in need.get(kind, ()):
                        self.assertTrue(c.get(f), f"{sector}/{kind}/{c['name']}: missing '{f}'")

    def test_no_company_in_two_sectors_or_with_a_shared_tenant(self):
        names, ids = {}, {}
        for sector, cfg in self.data.items():
            for kind, items in cfg.items():
                for c in items:
                    key_name = (kind, c["name"])
                    if key_name in names and names[key_name] != sector:
                        # known case: Intertek is listed twice inside one sector only
                        self.fail(f"{c['name']} is in {names[key_name]} and {sector}")
                    names[key_name] = sector
                    ident = {"workday": (c.get("host"), c.get("tenant"), c.get("site")),
                             "greenhouse": (c.get("board"),),
                             "smartrecruiters": (c.get("company_id"),),
                             "lever": (c.get("company_id"),),
                             "ashby": (c.get("board"),)}.get(kind)
                    if ident:
                        ident = (kind,) + ident
                        other = ids.setdefault(ident, c["name"])
                        self.assertEqual(other, c["name"], f"{ident} used by '{other}' and '{c['name']}'")

    def test_policy_exclusions_not_scraped(self):
        excluded = json.loads((BASE / "sectors" / "excluded.json").read_text(encoding="utf-8"))
        flat = {x.lower() if isinstance(x, str) else x.get("name", "").lower()
                for x in (excluded if isinstance(excluded, list)
                          else [i for v in excluded.values() for i in (v if isinstance(v, list) else [])])}
        scraped = {c["name"].lower() for cfg in self.data.values() for k, v in cfg.items()
                   if k != "manual" for c in v}
        # service-type configs the user has not yet decided on are tracked in the README
        pending = {"worley", "wood", "kbr", "fluor", "parsons", "fugro", "bureau veritas", "dnv",
                   "intertek", "sgs", "tüv süd", "aon", "gallagher", "marsh mclennan", "atkinsréalis",
                   # also on the excluded list but scraped: needs the user's decision
                   "technip energies", "johnson controls", "labcorp"}
        self.assertEqual(sorted((flat & scraped) - pending), [])


class ScrapeAll(unittest.TestCase):
    def test_combine_tags_sector(self):
        import scrape_all
        merged = scrape_all.combine(["fintech", "energy"])
        self.assertTrue(merged["workday"])
        self.assertTrue(all(c["sector"] in ("fintech", "energy") for c in merged["workday"]))
        self.assertIn("fintech", scrape_all.ready_sectors())


if __name__ == "__main__":
    unittest.main()
