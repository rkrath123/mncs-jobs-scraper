"""Browser test of the ATS report's "Where" (scope) filter (all-ats-scrape/jobs_report.py), in headless Chrome.

A small india_raw.parquet is built (4 India jobs, 2 worldwide-remote, 3 remote with no country, 1 with no location), the real
`jobs_report.py --build-only` makes the page, a driver script changes the filters like a user, and the rows the page
shows are compared with what is expected. Skipped when Chrome is not installed (set CHROME_BIN to point at it).

    python3 -m unittest tests.test_ats_report_html -v      (from the project folder)
"""
import datetime as dt
import html
import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from urllib.parse import urlparse
from pathlib import Path

import pandas as pd

BASE = Path(__file__).resolve().parent.parent
CHROME = next((p for p in (
    os.environ.get("CHROME_BIN", ""),
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    shutil.which("google-chrome") or "", shutil.which("chromium") or "",
    shutil.which("chromium-browser") or "", shutil.which("chrome") or "") if p and Path(p).exists()), None)

KEYS = ["devops", "sre", "mlops", "kubernetes", "llmops", "hpc", "ai_engineer"]
DRIVER = """<script>
const out={};
const rows=()=>[...document.querySelectorAll("#body tr")].map(tr=>[...tr.children].map(td=>td.textContent.trim()));
const set=(id,v)=>{$(id).value=v;$(id).dispatchEvent(new Event("input"))};
const locs=()=>rows().map(r=>r[3]);
out.default=locs();
const dflt=()=>[$("undated").checked,$("match").value,document.querySelector("#days .on").dataset.v];
out.defaults=dflt();
for(const v of ["in","ww","un","no"]){set("scope",v);out["scope_"+v]=locs()}
set("scope","ww");set("work","remote");out.ww_remote=locs();
set("work","none");out.ww_none=locs();
set("work","");set("scope","un");out.un_tags=rows().map(r=>r[5]);
$("reset").click();out.reset=[$("scope").value,...locs()];
out.defaults_after_reset=dflt();
const pre=document.createElement("pre");pre.id="result";pre.textContent=JSON.stringify(out);document.body.appendChild(pre);
</script></body>"""


def make_row(i, loc, ww, remote=False):
    now = pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%dT%H:%M:%S+00:00")
    r = dict(ats_type="greenhouse", company=f"Co{i}", title=f"DevOps Engineer {i}", location=loc, country_iso="",
             employment_type="", department="", posted_at=now, url=f"https://x/{i}", apply_url="",
             first_seen="2026-12-01", ww=ww, desc_place="Pune" if ww == 3 else "", is_remote="True" if remote else "", loc_remote=remote,
             loc_hybrid=False, desc_remote_strong=False, desc_remote_any=False, desc_hybrid=False)
    for k in KEYS:
        r[k + "_t"] = k == "devops"
        r[k + "_d"] = False
    return r


@unittest.skipUnless(CHROME, "Chrome / Chromium not installed")
class AtsScopeFilter(unittest.TestCase):
    def test_scope_filter_and_remote_tags(self):
        folder = BASE / "all-ats-scrape" / "output" / dt.date.today().isoformat()
        if folder.exists():
            self.skipTest(f"{folder} exists; not touching it")
        folder.mkdir(parents=True)
        try:
            rows = [make_row(1, "Bengaluru, India", 0), make_row(2, "Pune, India", 0),
                    make_row(3, "India (Remote)", 0, True), make_row(4, "Hyderabad", 0),
                    make_row(5, "Worldwide", 1), make_row(6, "Remote - Global", 1, True),
                    make_row(7, "Remote", 2, True), make_row(8, "Remote", 2, True), make_row(9, "Remote", 2, True),
                    make_row(10, "", 3)]
            pd.DataFrame(rows).to_parquet(folder / "india_raw.parquet")
            (folder / "snapshot.txt").write_text(dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
            subprocess.run([sys.executable, "all-ats-scrape/jobs_report.py", "--build-only", "--skip-page-dates"],
                           cwd=BASE, check=True, capture_output=True)
            page = folder / "t.html"
            page.write_text((folder / "india_jobs_report.html").read_text().replace("</body>", DRIVER, 1))
            p = subprocess.run([CHROME, "--headless=new", "--disable-gpu", "--virtual-time-budget=5000", "--dump-dom",
                                page.resolve().as_uri()], capture_output=True, text=True, timeout=60)
            out = json.loads(html.unescape(re.search(r'<pre id="result">(.*?)</pre>', p.stdout, re.S).group(1)))
        finally:
            shutil.rmtree(folder)
        india = ["Bengaluru, India", "Pune, India", "India (Remote)", "Hyderabad"]
        self.assertEqual(len(out["default"]), 10)
        self.assertEqual(out["scope_no"], ["Pune (named in the description)"])
        self.assertEqual(out["defaults"], [True, "", "14"])  # include undated ticked, title + description, all 14 days
        self.assertEqual(out["defaults_after_reset"], [True, "", "14"])
        self.assertEqual(out["scope_in"], india)
        self.assertEqual(out["scope_ww"], ["Worldwide", "Remote - Global"])
        self.assertEqual(out["scope_un"], ["Remote"] * 3)
        self.assertEqual(out["ww_remote"], ["Worldwide", "Remote - Global"])  # "Worldwide" counts as remote
        self.assertEqual(out["ww_none"], [])
        self.assertTrue(all("country not stated" in t for t in out["un_tags"]))
        self.assertEqual(out["reset"][0], "")
        self.assertEqual(len(out["reset"]) - 1, 10)


if __name__ == "__main__":
    unittest.main()


class WorkdayLocation(unittest.TestCase):
    """parse_wd_location (jobs_report.py is a script, so its source is extracted)."""

    @classmethod
    def setUpClass(cls):
        src = (BASE / "all-ats-scrape" / "jobs_report.py").read_text()
        ns = {"re": re}
        for pat in (r"^cities = .*$", r"^CITY_NAME = .*$", r"^CITY_RX = .*$"):
            exec(re.search(pat, src, re.M).group(0), ns)
        exec(re.search(r"^def job_cities\(.*?(?=^# -{10})", src, re.S | re.M).group(0), ns)
        ns["urlparse"] = urlparse
        exec(re.search(r"^def parse_wd_location\(.*?(?=^def )", src, re.S | re.M).group(0), ns)
        exec(re.search(r"^def workday_slug_location\(.*?(?=^def )", src, re.S | re.M).group(0), ns)
        cls.parse = staticmethod(ns["parse_wd_location"])
        cls.slug = staticmethod(ns["workday_slug_location"])

    def test_india_by_country_by_city_and_by_text(self):
        self.assertEqual(self.parse({"location": "Bengaluru", "country": {"descriptor": "India"}}), (True, "Bengaluru, India"))
        self.assertEqual(self.parse({"location": "Pune"}), (True, "Pune, India"))
        self.assertEqual(self.parse({"location": "Remote, India"}), (True, "Remote, India"))
        self.assertEqual(self.parse({"location": "Gurugram", "additionalLocations": ["Mumbai"]}), (True, "Gurugram; Mumbai, India"))

    def test_second_location_in_india_counts(self):
        ok, text = self.parse({"location": "London", "country": {"descriptor": "United Kingdom"}, "additionalLocations": ["Hyderabad"]})
        self.assertTrue(ok)
        self.assertIn("Hyderabad", text)

    def test_other_countries_are_not_india(self):
        self.assertEqual(self.parse({"location": "Indianapolis", "country": {"descriptor": "United States of America"}})[0], False)
        self.assertEqual(self.parse({"location": "Toronto", "country": {"descriptor": "Canada"}})[0], False)
        self.assertEqual(self.parse({})[0], False)

    def test_place_in_the_workday_link(self):
        base = "https://accenture.wd103.myworkdayjobs.com/AccentureCareers/job/"
        self.assertEqual(self.slug(base + "Bengaluru/Tech-Lead_ATCI-1"), ("Bengaluru", True))
        self.assertEqual(self.slug(base + "Navi-Mumbai/Dev_1"), ("Navi Mumbai", True))
        self.assertEqual(self.slug(base + "Lisbon-Exeo-Lumnia/Dev_1"), ("Lisbon Exeo Lumnia", False))
        self.assertEqual(self.slug("https://x.wd5.myworkdayjobs.com/en-US/site/job/Remote-India/Dev_1"), ("Remote India", True))
        self.assertEqual(self.slug("https://x.wd5.myworkdayjobs.com/site/job/Dev_1"), ("", False))


class PlaceFromText(unittest.TestCase):
    """place_from_text: jobs with no location (ww=3) are placed from the title / description when it names India."""

    @classmethod
    def setUpClass(cls):
        src = (BASE / "all-ats-scrape" / "jobs_report.py").read_text()
        ns = {"re": re, "pd": pd}
        for pat in (r"^cities = .*$", r"^CITY_NAME = .*$", r"^CITY_RX = .*$"):
            exec(re.search(pat, src, re.M).group(0), ns)
        exec(re.search(r"^def job_cities\(.*?(?=^# -{10})", src, re.S | re.M).group(0), ns)
        exec(re.search(r"^def place_from_text\(.*?(?=^SNAPSHOT)", src, re.S | re.M).group(0), ns)
        cls.fn = staticmethod(ns["place_from_text"])

    def run_rows(self, rows):
        base = dict(ww=3, location="", title="Engineer", desc_place="", desc_remote_strong=False, loc_remote=False, is_remote="")
        d = pd.DataFrame([{**base, **r} for r in rows])
        return self.fn(d)

    def test_city_in_title_makes_an_india_job(self):
        out = self.run_rows([{"title": "AI Engineer | Bengaluru | Assurance"}])
        self.assertEqual(out.iloc[0]["ww"], 0)
        self.assertEqual(out.iloc[0]["location"], "Bengaluru, India")

    def test_india_in_description_is_kept_and_shown(self):
        out = self.run_rows([{"desc_place": "pune"}, {"desc_place": "India"}])
        self.assertEqual(list(out["location"]), ["Pune (named in the description)", "India (named in the description)"])
        self.assertEqual(list(out["india_desc"]), [1, 1])

    def test_unknown_ones_are_kept_as_no_location(self):
        out = self.run_rows([{"title": "A"}, {"desc_remote_strong": True, "title": "B"}])
        self.assertEqual(list(out["title"]), ["A", "B"])
        self.assertEqual(list(out["ww"]), [3, 3])
        self.assertEqual(list(out["india_desc"]), [0, 0])

    def test_jobs_that_have_a_location_are_not_touched(self):
        out = self.run_rows([{"ww": 0, "location": "Pune, India", "title": "X"}, {"ww": 2, "location": "Remote", "title": "Y"}])
        self.assertEqual(list(out["title"]), ["X", "Y"])
