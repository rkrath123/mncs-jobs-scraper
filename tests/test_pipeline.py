"""End-to-end test of what the scrape_all_sector workflow does, offline: shard scans -> rescue -> merge ->
build_site -> the published index.html (its embedded job data), jobs.csv and the "already seen" state.
The career sites are fakes; everything after the fetchers is the real code.

    python3 -m pytest tests/test_pipeline.py -q
"""
import csv
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import jobs_engine as je  # noqa: E402

KEYWORDS = "devops,sre"
SITES = [  # (name, sector); sorted by name they are sharded 0/2 -> Alpha, Charlie; 1/2 -> Bravo, Delta
    ("Alpha", "fintech"), ("Bravo", "energy"), ("Charlie", "fintech"), ("Delta", "energy")]


def iso(days_ago):
    return (date.today() - timedelta(days=days_ago)).isoformat()


class Pipeline(unittest.TestCase):
    """Alpha/Bravo/Charlie answer; Delta is down on the first pass and answers when the rescue asks again."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = Path(self.tmp.name)
        self.cfg = self.d / "c.json"
        self.cfg.write_text(json.dumps({
            "workday": [{"name": n, "host": "h", "tenant": "t", "site": "s", "sector": s} for n, s in SITES],
            "manual": [{"name": "Manual Co", "platform": "x", "url": "https://m.example", "sector": "energy"}]}))
        self.out = self.d / "out"
        self.shards = self.d / "shards"
        self.searches = []            # the sites a fetcher was really asked for
        self.delta_up = False
        self.fps = {}                 # company -> fingerprint the fake site answers with
        self.extra = {}               # company -> extra job rows (a newly posted job)
        je.SITE_FPS.clear()
        self.addCleanup(je.SITE_FPS.clear)

    # ----- fakes
    def rows(self, name):
        base = [("DevOps Engineer", "Pune, India", 1, "devops"), ("Senior SRE", "Bengaluru, India (Hybrid)", 4, "sre"),
                ("Cloud DevOps", "Remote - India", 9, "devops")]
        return base + self.extra.get(name, [])

    def fetcher(self, c, a):
        self.searches.append(c["name"])
        if c["name"] == "Delta" and not self.delta_up:
            raise RuntimeError("HTTP Error 429: Too Many Requests")
        return [je.make_job(c["name"], "workday", t, loc, iso(age), age, f"https://{c['name'].lower()}/{i}", i, term)
                for i, (t, loc, age, term) in enumerate(self.rows(c["name"]))]

    # ----- the workflow's steps
    def main(self, *extra):
        argv = ["prog", "--config", str(self.cfg), "--output-dir", str(self.out), "--show-all",
                "--retry-failed", "0", "--keywords", KEYWORDS, "--skills", "Docker", *extra]
        out = io.StringIO()
        with mock.patch.object(sys, "argv", argv), mock.patch.dict(je.FETCHERS, {"workday": self.fetcher}), \
                mock.patch.object(je, "workday_fingerprint", lambda c, a: self.fps.get(c["name"])), \
                redirect_stdout(out), redirect_stderr(io.StringIO()):
            je.main("All sectors", str(self.cfg), str(self.out))
        return out.getvalue()

    def scrape_and_publish(self, rescue=True):
        self.shards.mkdir(exist_ok=True)
        for f in self.shards.glob("*.json"):
            f.unlink()
        for i in (0, 1):
            je.SITE_FPS.clear()          # every shard is a process of its own
            self.main("--shard", f"{i}/2", "--dump-jobs", str(self.shards / f"{i}.json"))
        if rescue:
            je.SITE_FPS.clear()
            self.main("--rescue", str(self.shards), "--expect-shards", "2", "--shard", "0/1",
                      "--dump-jobs", str(self.shards / "rescue-0.json"))
        je.SITE_FPS.clear()
        summary = self.main("--merge-jobs", str(self.shards), "--expect-shards", "2")
        return summary, self.build_site()

    def build_site(self):
        """tools/build_site.py reads <repo>/output/all: run a copy of it in a scratch repo layout."""
        repo = self.d / "repo"
        (repo / "tools").mkdir(parents=True, exist_ok=True)
        shutil.copy(BASE / "tools" / "build_site.py", repo / "tools" / "build_site.py")
        shutil.rmtree(repo / "output", ignore_errors=True)
        shutil.copytree(self.out, repo / "output" / "all")
        site = self.d / "site"
        done = subprocess.run([sys.executable, str(repo / "tools" / "build_site.py"), str(site)],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return site

    @staticmethod
    def report_data(site):
        page = (site / "index.html").read_text(encoding="utf-8")
        m = re.search(r"const D = (\{.*?\});\n", page, re.S)
        assert m, "the page has no embedded data"
        return json.loads(m.group(1))

    # ----- tests
    def test_published_report_has_every_job_failed_sites_and_manual_links(self):
        summary, site = self.scrape_and_publish(rescue=False)
        data = self.report_data(site)
        self.assertIn("4 sites scanned, 1 failed, 9 matching", summary)
        self.assertEqual(sorted(data["failed"]), ["Delta"])
        self.assertIn("429", data["failed"]["Delta"])
        self.assertEqual(data["manual"][0]["url"], "https://m.example")
        got = {(j["company"], j["title"], j["url"]) for j in data["jobs"]}
        want = {(n, t, f"https://{n.lower()}/{i}") for n in ("Alpha", "Bravo", "Charlie")
                for i, (t, *_rest) in enumerate(self.rows(n))}
        self.assertEqual(got, want)
        self.assertEqual(len(data["jobs"]), len(got))            # no job twice
        for j in data["jobs"]:
            self.assertEqual(j["posted"], iso(j["age_days"]))     # the date column agrees with the age
            self.assertEqual(j["first_seen"], date.today().isoformat())
            self.assertEqual(j["sector"], dict(SITES)[j["company"]])
        by_title = {j["title"]: j for j in data["jobs"] if j["company"] == "Alpha"}
        self.assertEqual(by_title["DevOps Engineer"]["relevance"], "title")
        self.assertEqual(by_title["Senior SRE"]["work_mode"], "hybrid")
        self.assertEqual(by_title["Cloud DevOps"]["work_mode"], "remote")
        self.assertEqual(by_title["Senior SRE"]["cities"], ["Bengaluru"])

    def test_the_csv_and_the_page_list_the_same_jobs(self):
        _summary, site = self.scrape_and_publish(rescue=False)
        data = self.report_data(site)
        with open(next((site / "reports").glob("*/jobs.csv")), encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(sorted(r["url"] for r in rows), sorted(j["url"] for j in data["jobs"]))
        self.assertTrue((site / "reports" / "index.html").exists())
        self.assertTrue((site / "state" / "seen_jobs.json").exists())

    def test_rescue_brings_the_failed_site_back_into_the_report(self):
        self.delta_up = False
        self.scrape_and_publish(rescue=False)
        self.delta_up = True                              # a fresh runner is not throttled
        summary, site = self.scrape_and_publish(rescue=True)
        data = self.report_data(site)
        self.assertIn("4 sites scanned, 0 failed, 12 matching", summary)
        self.assertEqual(data["failed"], {})
        self.assertEqual(sum(j["company"] == "Delta" for j in data["jobs"]), 3)

    def test_unchanged_sites_are_not_searched_again_and_a_changed_one_shows_its_new_job(self):
        self.delta_up = True
        self.fps = {n: f"3|3|/{n}" for n, _s in SITES}
        _s, site = self.scrape_and_publish(rescue=False)
        first = self.report_data(site)
        self.assertEqual(sorted(self.searches), ["Alpha", "Bravo", "Charlie", "Delta"])
        state = json.loads((site / "state" / "seen_jobs.json").read_text())
        self.assertEqual(sorted(state["_sites"]), ["Alpha", "Bravo", "Charlie", "Delta"])

        # second run: nothing changed -> no site is searched, the report is the same
        self.searches.clear()
        _s, site = self.scrape_and_publish(rescue=False)
        second = self.report_data(site)
        self.assertEqual(self.searches, [])
        self.assertEqual({(j["url"], j["title"], j["posted"], j["relevance"], tuple(j["matched"]))
                          for j in second["jobs"]},
                         {(j["url"], j["title"], j["posted"], j["relevance"], tuple(j["matched"]))
                          for j in first["jobs"]})
        self.assertEqual(second["failed"], {})

        # third run: Bravo posted a job -> its fingerprint changes and only it is searched again
        self.fps["Bravo"] = "4|4|/new,/Bravo"
        self.extra["Bravo"] = [("New DevOps Lead", "Pune, India", 0, "devops")]
        self.searches.clear()
        _s, site = self.scrape_and_publish(rescue=False)
        third = self.report_data(site)
        self.assertEqual(self.searches, ["Bravo"])
        self.assertEqual(len(third["jobs"]), len(first["jobs"]) + 1)
        new = [j for j in third["jobs"] if j["title"] == "New DevOps Lead"]
        self.assertEqual(len(new), 1)
        self.assertEqual(new[0]["age_days"], 0)

    def test_a_site_that_failed_is_not_remembered_as_having_no_jobs(self):
        self.fps = {n: f"3|3|/{n}" for n, _s in SITES}      # Delta's fingerprint reads fine, its search is throttled
        _s, site = self.scrape_and_publish(rescue=False)
        self.assertEqual(sorted(self.report_data(site)["failed"]), ["Delta"])
        self.assertNotIn("Delta", json.loads((site / "state" / "seen_jobs.json").read_text())["_sites"])
        self.delta_up = True
        self.searches.clear()
        _s, site = self.scrape_and_publish(rescue=False)
        self.assertEqual(self.searches, ["Delta"])           # only the site that has no memory is searched
        data = self.report_data(site)
        self.assertEqual(data["failed"], {})
        self.assertEqual(sum(j["company"] == "Delta" for j in data["jobs"]), 3)

    def test_new_keywords_search_every_site_again(self):
        self.delta_up = True
        self.fps = {n: "1|1|/x" for n, _s in SITES}
        self.scrape_and_publish(rescue=False)
        self.searches.clear()
        global KEYWORDS
        old, KEYWORDS = KEYWORDS, "devops,sre,kubernetes"
        self.addCleanup(lambda: globals().update(KEYWORDS=old))
        self.scrape_and_publish(rescue=False)
        self.assertEqual(sorted(self.searches), ["Alpha", "Bravo", "Charlie", "Delta"])

    def test_a_lost_shard_is_reported_as_failed_not_silently_dropped(self):
        self.delta_up = True
        self.scrape_and_publish(rescue=False)
        (self.shards / "1.json").unlink()                 # its runner crashed
        je.SITE_FPS.clear()
        summary = self.main("--merge-jobs", str(self.shards), "--expect-shards", "2")
        self.assertIn("2 failed", summary)                 # Bravo and Delta of shard 1
        data = self.report_data(self.build_site())
        self.assertEqual(sorted(data["failed"]), ["Bravo", "Delta"])
        self.assertEqual({j["company"] for j in data["jobs"]}, {"Alpha", "Charlie"})

    def test_the_second_publish_marks_nothing_new_that_was_seen_before(self):
        self.delta_up = True
        self.scrape_and_publish(rescue=False)
        state_file = self.out / "seen_jobs.json"
        state = json.loads(state_file.read_text())
        for url, e in state.items():
            if url != "_sites":
                e["first_seen"] = "2026-01-01"
        state_file.write_text(json.dumps(state))
        _s, site = self.scrape_and_publish(rescue=False)
        self.assertTrue(all(j["first_seen"] == "2026-01-01" for j in self.report_data(site)["jobs"]))


if __name__ == "__main__":
    unittest.main()
