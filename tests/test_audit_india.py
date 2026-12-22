"""Offline tests of tools/audit_india.py (the recall audit): what it flags as missed and what it leaves alone."""
import sys
import unittest
from pathlib import Path
from unittest import mock

BASE = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(BASE), str(BASE / "tools")]

import audit_india as A  # noqa: E402
import jobs_engine as je  # noqa: E402


def args():
    a = A.make_args()
    a.keywords = ["devops", "sre"]
    return a


class Locations(unittest.TestCase):
    def test_wide_pattern_knows_states_and_cities_the_engine_does_not(self):
        for text in ("Mysuru, Karnataka", "Remote - Tamil Nadu", "Visakhapatnam", "Navi Mumbai", "Kerala"):
            self.assertIsNotNone(A.WIDE_INDIA.search(text), text)
        for text in ("Indianapolis, IN", "Indiana", "London", "Remote", "Austin, Texas"):
            self.assertIsNone(A.WIDE_INDIA.search(text), text)

    def test_audit_flags_only_indian_looking_jobs_the_engine_rejects(self):
        jobs = [{"title": "SRE", "location": "Pune, India", "text": "", "country": ""},          # engine accepts
                {"title": "SRE", "location": "Mysuru", "text": "devops", "country": ""},          # engine rejects
                {"title": "SRE", "location": "Indianapolis, IN", "text": "", "country": ""},      # not India
                {"title": "SRE", "location": "Hubli", "text": "", "country": "India"}]            # country field accepts
        with mock.patch.dict(A.LISTERS, {"greenhouse": lambda c: iter(jobs)}):
            missed = A.audit_locations({"name": "X", "kind": "greenhouse"}, args())
        self.assertEqual([(m["location"], m["keywords"]) for m in missed], [("Mysuru", ["devops", "sre"])])


class Recall(unittest.TestCase):
    def run_audit(self, listed, scraped):
        c = {"name": "X", "kind": "workday"}
        with mock.patch.dict(A.INDIA_LISTERS, {"workday": lambda c, a: iter(listed)}), \
                mock.patch.dict(je.FETCHERS, {"workday": lambda c, a: scraped}):
            return A.audit_recall(c, args())

    @staticmethod
    def job(url, title, text=""):
        return {"url": url, "title": title, "location": "Pune", "text": text, "age": 3}

    def test_a_keyword_job_the_scraper_did_not_return_is_reported(self):
        r = self.run_audit([self.job("u1", "DevOps Engineer"), self.job("u2", "Accountant"),
                            self.job("u3", "Clerk", "we run SRE")],
                           [{"url": "u1"}])
        self.assertEqual((r["india_jobs"], r["keyword_jobs"], r["scraper_jobs"]), (3, 2, 1))
        self.assertEqual([m["url"] for m in r["missed"]], ["u3"])

    def test_nothing_is_missed_when_the_scraper_returns_every_keyword_job(self):
        r = self.run_audit([self.job("u1", "SRE"), self.job("u2", "Cook")], [{"url": "u1"}, {"url": "u9"}])
        self.assertEqual(r["missed"], [])


class BlankSearch(unittest.TestCase):
    def test_a_blank_keyword_matches_every_job_on_a_client_side_filter_only(self):
        a = args()
        a.keywords = [""]
        self.assertEqual(je.kw_hits("any title at all", a), [""])
        a.keywords = ["devops"]
        self.assertEqual(je.kw_hits("Senior DevOps Engineer", a), ["devops"])
        self.assertEqual(je.kw_hits("Accountant", a), [])


class Hidden(unittest.TestCase):
    def run_hidden(self, rows, details, exact=False):
        def fake(url, body=None, headers=None, **kw):
            if body is not None:
                return {"total": len(rows), "jobPostings": rows if body["offset"] == 0 else []}
            return {"jobPostingInfo": details[url.rsplit("/", 1)[-1]]}
        with mock.patch.object(je, "workday_scope", lambda c, a: ("api", "https://w", {}, None, {}, 0, 9, exact)), \
                mock.patch.object(je, "http_json", fake):
            return A.audit_hidden({"name": "X", "host": "h", "tenant": "t", "site": "S"}, args())

    @staticmethod
    def row(title, loc, path):
        return {"title": title, "locationsText": loc, "externalPath": "/job/" + path, "postedOn": "Posted 2 Days Ago"}

    def test_codes_and_multi_location_jobs_that_are_in_india_are_found(self):
        rows = [self.row("SRE", "PUN", "PUN/a"), self.row("Clerk", "PUN", "PUN/b"),
                self.row("DevOps", "2 Locations", "London/c"), self.row("SRE", "2 Locations", "London/d"),
                self.row("SRE", "Austin, TX", "Austin/e")]
        details = {"a": {"location": "PUN", "country": {"descriptor": "India"}, "jobDescription": "x"},
                   "c": {"location": "London", "additionalLocations": ["Bengaluru, Karnataka"], "jobDescription": ""},
                   "d": {"location": "London", "additionalLocations": ["Paris"], "jobDescription": ""},
                   "e": {"location": "Austin, TX", "country": {"descriptor": "United States of America"}}}
        r = self.run_hidden(rows, details)
        self.assertEqual(sorted(h["title"] for h in r["hidden"]), ["Clerk", "DevOps", "SRE"])  # PUN twice + job c
        self.assertEqual(sorted(h["title"] for h in r["hidden_recent_keyword"]), ["DevOps", "SRE"])
        self.assertEqual(r["pages_read"], 4)   # a PUN page, c, d and the Austin page: not every PUN job

    def test_a_site_with_a_country_filter_is_skipped(self):
        self.assertEqual(self.run_hidden([], {}, exact=True), {"skipped": "country filter"})


class OracleLister(unittest.TestCase):
    def test_it_reads_the_whole_site_and_keeps_the_jobs_of_the_country(self):
        calls = []
        pages = {0: [{"Id": "1", "Title": "Auditor", "PrimaryLocation": "Pune, India", "PrimaryLocationCountry": "IN",
                      "PostedDate": "2026-12-20"},
                     {"Id": "2", "Title": "Clerk", "PrimaryLocation": "Austin, US", "PrimaryLocationCountry": "US"}],
                 25: [{"Id": "3", "Title": "SRE", "PrimaryLocation": "London, UK", "PrimaryLocationCountry": "GB",
                       "secondaryLocations": [{"Name": "Bengaluru, India"}], "PostedDate": "2026-12-01"}]}

        def fake(url, *a, **k):
            offset = int(je.re.search(r"offset%3D(\d+)", url).group(1))
            calls.append((offset, "keyword" in url))
            return {"items": [{"TotalJobsCount": 26, "requisitionList": pages[offset]}]}
        with mock.patch.object(je, "http_json", fake):
            rows = list(A.india_oracle({"host": "h", "site": "CX_1"}, args()))
        self.assertEqual([r["title"] for r in rows], ["Auditor", "SRE"])
        self.assertEqual(calls, [(0, False), (25, False)])   # no keyword: a keyword search does not match locations


class Inventory(unittest.TestCase):
    @staticmethod
    def job(title, age, text=""):
        return {"title": title, "location": "Pune", "text": text, "age": age}

    def run_inventory(self, listed, kind="workday"):
        with mock.patch.dict(A.INDIA_LISTERS, {kind: lambda c, a: iter(listed)}), \
                mock.patch.object(je, "workday_scope", lambda c, a: (None,) * 7 + (True,)):
            return A.audit_inventory({"name": "X", "kind": kind}, args())

    def test_status_tells_no_india_jobs_from_no_matching_job(self):
        r = self.run_inventory([self.job("DevOps Engineer", 3), self.job("Cook", 2)])
        self.assertEqual((r["status"], r["india_jobs"], r["recent"], r["keyword_jobs"]), ("keyword_jobs_in_window", 2, 2, 1))
        r = self.run_inventory([self.job("Cook", 2), self.job("DevOps Engineer", 40)])
        self.assertEqual((r["status"], r["recent"], r["keyword_jobs"], r["newest_age"]), ("india_jobs_none_match_keywords", 1, 0, 2))
        r = self.run_inventory([self.job("DevOps Engineer", 40), self.job("SRE", 90)])
        self.assertEqual((r["status"], r["recent"]), ("india_jobs_all_older_than_window", 0))
        self.assertEqual(self.run_inventory([])["status"], "no_india_jobs_listed")

    def test_the_sites_of_one_company_are_added_up(self):
        one = {"status": "no_india_jobs_listed", "india_jobs": 0, "recent": 0, "keyword_jobs": 0, "newest_age": None, "sample": []}
        two = {"status": "india_jobs_none_match_keywords", "india_jobs": 31, "recent": 3, "keyword_jobs": 0,
               "newest_age": 1, "sample": ["Auditor"]}
        m = A.merge_inventory(one, two)
        self.assertEqual((m["status"], m["india_jobs"], m["recent"], m["newest_age"]),
                         ("india_jobs_none_match_keywords", 31, 3, 1))
        self.assertEqual(A.merge_inventory(two, {"error": "boom"})["india_jobs"], 31)   # an unread site keeps the rest

    def test_an_undated_job_counts_as_recent(self):
        self.assertEqual(self.run_inventory([self.job("SRE", None)])["status"], "keyword_jobs_in_window")

    def test_a_whole_board_is_filtered_to_india(self):
        rows = [{"title": "SRE", "location": "Bengaluru", "text": "", "country": "", "age": 2},
                {"title": "SRE", "location": "Mysuru", "text": "", "country": "", "age": 50},
                {"title": "SRE", "location": "Austin", "text": "", "country": "", "age": 1},
                {"title": "SRE", "location": "Remote", "text": "", "country": "India", "age": None}]
        with mock.patch.dict(A.LISTERS, {"greenhouse": lambda c: iter(rows)}):
            r = A.audit_inventory({"name": "X", "kind": "greenhouse"}, args())
        self.assertEqual((r["india_jobs"], r["recent"]), (3, 2))   # the 50-day-old job is outside the window

    def test_a_platform_without_its_own_lister_is_listed_with_a_blank_search(self):
        seen = []

        def fetcher(c, a):
            seen.append(a.keywords)
            return [{"url": "u", "title": "SRE", "location": "Pune", "text": "", "age_days": 1}]
        with mock.patch.dict(je.FETCHERS, {"sf_rss": fetcher}):
            r = A.audit_inventory({"name": "X", "kind": "sf_rss"}, args())
        self.assertEqual((seen, r["india_jobs"]), ([[""]], 1))


if __name__ == "__main__":
    unittest.main()
