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


if __name__ == "__main__":
    unittest.main()
