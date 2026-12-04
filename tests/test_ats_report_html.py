"""Browser test of the ATS report's "Where" (scope) filter (all-ats-scrape/jobs_report.py), in headless Chrome.

A small india_raw.parquet is built (4 India jobs, 2 worldwide-remote, 3 remote with no country), the real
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
for(const v of ["in","ww","un"]){set("scope",v);out["scope_"+v]=locs()}
set("scope","ww");set("work","remote");out.ww_remote=locs();
set("work","none");out.ww_none=locs();
set("work","");set("scope","un");out.un_tags=rows().map(r=>r[5]);
$("reset").click();out.reset=[$("scope").value,...locs()];
const pre=document.createElement("pre");pre.id="result";pre.textContent=JSON.stringify(out);document.body.appendChild(pre);
</script></body>"""


def make_row(i, loc, ww, remote=False):
    now = pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%dT%H:%M:%S+00:00")
    r = dict(ats_type="greenhouse", company=f"Co{i}", title=f"DevOps Engineer {i}", location=loc, country_iso="",
             employment_type="", department="", posted_at=now, url=f"https://x/{i}", apply_url="",
             first_seen="2026-12-01", ww=ww, is_remote="True" if remote else "", loc_remote=remote,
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
                    make_row(7, "Remote", 2, True), make_row(8, "Remote", 2, True), make_row(9, "Remote", 2, True)]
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
        self.assertEqual(len(out["default"]), 9)
        self.assertEqual(out["scope_in"], india)
        self.assertEqual(out["scope_ww"], ["Worldwide", "Remote - Global"])
        self.assertEqual(out["scope_un"], ["Remote"] * 3)
        self.assertEqual(out["ww_remote"], ["Worldwide", "Remote - Global"])  # "Worldwide" counts as remote
        self.assertEqual(out["ww_none"], [])
        self.assertTrue(all("country not stated" in t for t in out["un_tags"]))
        self.assertEqual(out["reset"][0], "")
        self.assertEqual(len(out["reset"]) - 1, 9)


if __name__ == "__main__":
    unittest.main()
