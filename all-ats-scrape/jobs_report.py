"""Extract India jobs matching keywords from the Stapply snapshot, then build the HTML report.

Usage: python3 all-ats-scrape/jobs_report.py [YYYY-MM-DD] [-k "a,b,c"] [--build-only] [--open]
  YYYY-MM-DD        run date / output folder (default: today)
  -k, --keywords "a,b"  comma-separated keywords to search instead of the defaults below. Matched as plain,
                    case-insensitive text in the title or description. Output goes to its own folder
                    all-ats-scrape/output/<date>_<keywords>/ so the default report is not overwritten.
  --build-only      skip the slow extract and rebuild the HTML from an existing folder's india_raw.parquet
                    (pass the same --keywords again if the folder was made with them)
  --open            open the finished report in your default browser
  --skip-page-dates don't look up missing posting dates from each job's own page (Workday, SuccessFactors,
                    recruiterbox, pinpoint, personio); those jobs then show n/a

Output goes to all-ats-scrape/output/<date>/: snapshot.txt, india_raw.parquet, india_jobs_report.html
"""
import argparse
import datetime as dt
import email.utils
import html as htmllib
import json
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse

import pandas as pd

ap = argparse.ArgumentParser(usage="python3 all-ats-scrape/jobs_report.py [YYYY-MM-DD] [-k 'a,b,c'] [--build-only] [--open]")
ap.add_argument("run_date", nargs="?", default=dt.date.today().isoformat())
ap.add_argument("-k", "--keywords")
ap.add_argument("--build-only", action="store_true")
ap.add_argument("--open", action="store_true", help="open the report in the default browser when done")
ap.add_argument("--skip-page-dates", action="store_true", help="don't look up missing posting dates from job pages")
cli = ap.parse_args()
BUILD_ONLY = cli.build_only
run_date = cli.run_date
try:
    dt.date.fromisoformat(run_date)
except ValueError:
    ap.error(f"'{run_date}' is not a date; use YYYY-MM-DD")

# keyword -> regex (applied to lower-cased text). Column names <key>_t / <key>_d are derived from the keys.
KW = {
    "devops": r"dev[- ]?ops|devsecops",
    "sre": r"\bsre\b|site reliability",
    "mlops": r"\bml[- ]?ops\b",
    "kubernetes": r"kubernetes|\bk8s\b",
    "llmops": r"\bllm[- ]?ops\b",
    "hpc": r"\bhpc\b|high[- ]performance comput",
    "ai_engineer": r"\bai engineer|\bai/ml engineer",
}
LABEL = {"ai_engineer": "ai engineer"}  # key -> text shown in the report, when different from the key

if cli.keywords is not None:
    terms = list(dict.fromkeys(t.strip().lower() for t in cli.keywords.split(",") if t.strip()))
    if not terms:
        ap.error("--keywords needs at least one non-empty keyword")
    if any("'" in t or '"' in t for t in terms):
        ap.error("--keywords cannot contain quotes")
    # Leading word boundary always; trailing one only for short terms (so "container" still matches "containers").
    # ("\b" would not see "SRE_AppTech" or "IN_SRE": the underscore counts as a letter there)
    KW = {f"k{i}": r"(^|[^a-z])" + re.escape(t) + (r"($|[^a-z])" if len(t) <= 4 else "") for i, t in enumerate(terms)}
    LABEL = {f"k{i}": t for i, t in enumerate(terms)}
    run_date += "_" + re.sub(r"\W+", "-", "-".join(terms)).strip("-")[:40]

folder = Path("all-ats-scrape/output") / run_date
raw_path = folder / "india_raw.parquet"
if BUILD_ONLY and not raw_path.exists():
    ap.error(f"--build-only needs {raw_path}, which doesn't exist. Run without --build-only first "
             f"(for a keyword run, pass the same -k as before).")
folder.mkdir(parents=True, exist_ok=True)

# India cities: used by the extract (a job is kept if its location mentions one) and for the report's City filter.
cities = ["bengaluru","bangalore","hyderabad","pune","mumbai","chennai","delhi","gurgaon","gurugram","noida","kolkata","ahmedabad","kochi","coimbatore","thiruvananthapuram","trivandrum","indore","jaipur","chandigarh","mohali","nagpur","vadodara","bhubaneswar","lucknow","mysore","mysuru","visakhapatnam","surat","bhopal","vijayawada","madurai","kozhikode","mangalore","mangaluru","nashik","patna","ranchi","dehradun","faridabad","ghaziabad","thane","gandhinagar","cochin","baner","gurgoan"]
# spelling variants -> one display name; every other city is shown as its own name, capitalised
CITY_NAME = {"bangalore": "Bengaluru", "gurgaon": "Gurugram", "mysore": "Mysuru", "trivandrum": "Thiruvananthapuram", "mangalore": "Mangaluru", "cochin": "Kochi", "baner": "Pune", "gurgoan": "Gurugram"}
CITY_RX = [(CITY_NAME.get(c, c.title()), re.compile(r"(?<![^\W_])" + re.escape(c))) for c in cities]


def job_cities(location):
    """Display names of every known city mentioned in a job's location text (empty if none, e.g. just 'India')."""
    s = location.lower()
    return list(dict.fromkeys(name for name, rx in CITY_RX if rx.search(s)))


# ---------------------------------------------------------------- 1. extract
MAX_AGE_DAYS = 14  # the report only has jobs posted in the last this many days (and jobs with no date)
if not BUILD_ONLY:
    import duckdb

    manifest_url = "https://storage.stapply.ai/jobs/v1/manifest.json"
    with urllib.request.urlopen(manifest_url, timeout=60) as resp:
        (folder / "snapshot.txt").write_text(json.load(resp)["generated_at"])

    con = duckdb.connect()
    con.execute("INSTALL httpfs; LOAD httpfs;")
    u = "https://storage.stapply.ai/jobs/v1/all.parquet"
    # In India if: the country code says so, or the text says "India" (but not "Little India, Singapore"), or it names
    # a known city (at the start of a word: "Kağıthane" is not Thane), or it is a bare country code / site code that
    # some ATSs use instead of a place ("IN", "IND-BLR-...", "IN - HYD-...", "Remote, in", "Kochi, IN, 682303",
    # "IN-Rajasthan", "..., Rajasthan, IND"). A city name alone does not count when the dataset says the job is in
    # another country, the text has no India marker and it is not a list of places (the dataset's country is the
    # first place of a list) ("Delhi, NY", "Surat Thani, Thailand", "Hyderabad, Pakistan");
    # the dataset's country is sometimes wrong ("Hyderabad, IN" filed under US), so a marker overrules it.
    # A job open in several countries counts when India is one of them (see `locations` below).
    marker = "india|, ?in($|[,; ])|^in[- ]|^ind[- ]|, ?ind($|[,;])"
    loc = " OR ".join([
        "country_iso='IN'",
        "regexp_matches(replace(lower(location), 'little india', ''), '\\bindia\\b')",
        "(regexp_matches(lower(location), '(^|[^\\pL])(" + "|".join(cities) + ")') AND NOT (coalesce(country_iso, '') NOT IN ('', 'IN')"
        f" AND NOT regexp_matches(lower(location), '{marker}') AND NOT regexp_matches(location, '[|;/]')))",
        "regexp_matches(location, '^IN-([A-Z]{2}-|Goa|Rajasthan|Karnataka|Uttarakhand|Maharashtra|Gujarat|Kerala|Haryana|Punjab|Delhi)')",
        "regexp_matches(lower(location), ', ?ind($|[,;])')",
        "regexp_matches(location, '[|;] ?IND-')",  # "Colombo, Sri Lanka | IND-BLR-..."
        "regexp_matches(location, '^(MH|KA|TN|TS|AP|DL|HR|UP|GJ|WB|RJ|KL), IN$')",  # "MH, IN"
        "regexp_matches(lower(location), '[(;] ?in ?;|; ?in ?\\)')",  # "Remote (IN; BR; AR)"
        # a job open in several countries: the dataset lists them all in `locations`, `location` is only the first
        "regexp_matches(coalesce(locations, ''), '\"country_iso\":\"IN\"')",
        "lower(trim(location)) = 'in'",
        "regexp_matches(lower(location), '^ind[- ]|^in ?- ?(tdc|hyd|blr|remote)')",
        "regexp_matches(location, ', in$')",
        "regexp_matches(lower(location), ', in, [0-9]{3} ?[0-9]{3}$')",
    ])

    # Jobs with no India place that can still be done from India or may be in India:
    #  ww=1 the location says worldwide / global / anywhere / APAC ("Worldwide", "Remote - Global", "Any Location / Remote",
    #       "Anywhere in the World", "Remote APAC")
    #  ww=2 the location is just "Remote" and the dataset has no country for it (it may be US-only: the page tags it)
    #  ww=3 the dataset has no location and no country at all (e.g. most of Accenture's Workday jobs, many are in India).
    #       Workday ones are looked up in the job's own API at build time (fill_workday_locations); the rest stay ww=3.
    # ww=0 is an India job by the rule above.
    ww1 = ("(regexp_matches(lower(trim(location)), '^(worldwide|world wide|global|anywhere|any location|apac|asia pacific|asia|"
           "(remote ?[-,(] ?|global ?[-,(] ?|world ?wide ?[-,(] ?|any location ?[-/(,] ?|apac ?[-,(] ?)"
           "(remote|global|worldwide|world wide|anywhere|apac|asia|international)\\)?)$') OR "
           "regexp_matches(lower(location), 'anywhere in the world|work from anywhere|remote ?[-,(/]? ?apac|apac ?[-,(/]? ?remote'))")
    ww2 = "(regexp_matches(lower(trim(location)), '^remote( job)?$') AND coalesce(country_iso, '') = '')"
    ww3 = "(coalesce(trim(location), '') = '' AND coalesce(country_iso, '') = '')"

    def flags(col, suffix):
        return ", ".join(f"regexp_matches(lower({col}), '{r}') AS {k}_{suffix}" for k, r in KW.items())

    # Work-mode signals. is_remote is the ATS's own flag; the rest are text signals.
    REMOTE_STRONG = (r"fully remote|100% remote|remote[- ]first|remote[- ]friendly|remote position|remote role|"
                     r"remote work|remote opportunit|work(ing)? remotely|work from home|\bwfh\b|work from anywhere|"
                     r"remote \(|\(remote|remote/|/remote|remote or hybrid|hybrid or remote|can be remote|is remote|be remote")
    MODE = (
        "is_remote, "
        "regexp_matches(lower(location), '\\bremote\\b') AS loc_remote, "
        "regexp_matches(lower(location), 'hybrid') AS loc_hybrid, "
        f"regexp_matches(lower(description), '{REMOTE_STRONG}') AS desc_remote_strong, "
        "regexp_matches(lower(description), '\\bremote(ly)?\\b') AS desc_remote_any, "
        "regexp_matches(lower(description), 'hybrid') AS desc_hybrid"
    )

    # The day the dataset first listed a job (its `uuid` is a UUIDv7 stamped then). A job is posted before it is listed,
    # so a job with no posting date that was first listed before the cutoff was posted before it too: it is left out
    # (this removes most of the "n/a" jobs, e.g. all of the older manatal ones, without looking at any page).
    FIRST_SEEN_SQL = "strftime(epoch_ms(('0x' || replace(substr(uuid, 1, 13), '-', ''))::BIGINT), '%Y-%m-%d')"
    cutoff = (dt.date.today() - dt.timedelta(days=MAX_AGE_DAYS)).isoformat()
    place_rx = "|".join(re.escape(c) for c in cities)  # the first India place the description names (for jobs with no location)
    any_t = " OR ".join(f"regexp_matches(lower(title), '{r}')" for r in KW.values())
    any_d = " OR ".join(f"regexp_matches(lower(description), '{r}')" for r in KW.values())
    con.execute(f"""
    COPY (
     SELECT ats_type, company, title, location, country_iso, employment_type, department, posted_at, url, apply_url,
            {FIRST_SEEN_SQL} AS first_seen,
            CASE WHEN coalesce(({loc}), false) THEN 0 WHEN {ww1} THEN 1 WHEN {ww3} THEN 3 ELSE 2 END AS ww,
            regexp_extract(description, '(?i)(?:^|[^a-z])(india|' || '{place_rx}' || ')(?:$|[^a-z])', 1) AS desc_place,
            {MODE},
            {flags('title','t')}, {flags('description','d')}
     FROM '{u}'
     WHERE (({loc}) OR {ww1} OR {ww2} OR {ww3}) AND (({any_t}) OR ({any_d}))
       AND ((coalesce(posted_at, '') <> '' AND substr(posted_at, 1, 10) >= '{cutoff}')
            OR (coalesce(posted_at, '') = '' AND (uuid IS NULL OR {FIRST_SEEN_SQL} >= '{cutoff}')))
    ) TO '{raw_path}' (FORMAT parquet)
    """)
    print(con.execute(f"select count(*) from '{raw_path}'").fetchall(), "->", raw_path)
    con.close()

# ---------------------------------------------------------------- 2. build report
# The Stapply dataset has no posting date for some ATSs, but each job's own page does. Look each one up once
# (curl: Workday throttles Python's urllib but not curl) and remember it in all-ats-scrape/posted_dates.json. A job's posting
# date never changes, so after the first run only newly seen jobs are looked up.
# Jobvite dates come from the company's XML feed, see fill_from_jobvite.
# Google jobs are dated from their page's embedded data, see fill_from_google.
# ATSs with no date anywhere (manatal, jazzhr, ...) stay n/a.
# SuccessFactors sites that hide the date on the job page (HCLTech, ...) are asked through their search API, see
# fill_from_sf_api.
DATES_CACHE = Path("all-ats-scrape/posted_dates.json")
WD_LOCALE = re.compile(r"^[a-z]{2}([-_][A-Za-z]{2})?$")
# ats_type -> how to read the date from the job's page (regexes tried in order, first match wins)
PAGE_DATE_ATS = {
    "workday": None,  # JSON API instead of the page, see workday_api_url
    "successfactors": [r'itemprop="datePosted"\s+content="([^"]+)"', r'"datePosted"\s*:\s*"([^"]+)"',
                       r'Posting Start Date:\s*</span>\s*<span[^>]*>\s*([^<]+?)\s*</span>'],
    "breezy": [r'"datePosted"\s*:\s*"([^"]+)"'],  # dataset date is wrong for breezy (often months too late): override it
    "recruiterbox": [r'"datePosted"\s*:\s*"([^"]+)"'],
    "pinpoint": [r'"datePosted"\s*:\s*"([^"]+)"'],
    "talentbrew": [r'"datePosted"\s*:\s*"([^"]+)"'],
    "ycombinator": [r'"datePosted"\s*:\s*"([^"]+)"'],
    "icims": [r'"datePosted"\s*:\s*"([^"]+)"'],
    "hiringthing": [r'"datePosted"\s*:\s*"([^"]+)"'],
    "careerplug": [r'"datePosted"\s*:\s*"([^"]+)"'],
    "gupy": [r'"datePosted"\s*:\s*"([^"]+)"'],
    "meta": [r'"datePosted"\s*:\s*"([^"]+)"'],
    "hrmos": [r'"datePosted"\s*:\s*"([^"]+)"'],
    "personio": [r'published_at\\?"\s*:\s*\\?"([^"\\]+)'],
    # Only some Avature sites show a date (e.g. Lenovo, Xerox); others have none and stay n/a.
    "avature": [r'field__label">\s*Date:?\s*</div>\s*<div[^>]*>\s*([^<]+?)\s*</div>'],
}


# ATSs whose dataset date is unreliable: always use the page's date when it has one
OVERRIDE_DATE_ATS = {"breezy"}


def workday_api_url(url):
    """https://<tenant>.wdN.myworkdayjobs.com/[locale/]<site>/job/<path> -> the job's public JSON endpoint."""
    p = urlparse(url)
    parts = [s for s in p.path.split("/") if s]
    if parts and WD_LOCALE.match(parts[0]) and "job" in parts[2:]:
        parts = parts[1:]
    i = parts.index("job")
    return f"{p.scheme}://{p.netloc}/wday/cxs/{p.netloc.split('.')[0]}/{parts[i - 1]}/{'/'.join(parts[i:])}"


def to_iso_date(s):
    """'2026-09-23T11:25:14+01:00' | 'Thu Nov 12 00:00:00 UTC 2026' | '1/16/26' -> '2026-09-23' (None if unreadable)."""
    s = s.strip()
    if m := re.match(r"\d{4}-\d{2}-\d{2}", s):
        return m.group(0)
    if m := re.match(r"[A-Z][a-z]{2} ([A-Z][a-z]{2}) (\d{1,2}) [\d:]+ \w+ (\d{4})$", s):
        return dt.datetime.strptime(" ".join(m.groups()), "%b %d %Y").date().isoformat()
    if m := re.match(r"(?:[A-Za-z]+, )?([A-Za-z]+) (\d{1,2}), (\d{4})$", s):  # 'Monday, September 28, 2026'
        for fmt in ("%B %d %Y", "%b %d %Y"):
            try:
                return dt.datetime.strptime(" ".join(m.groups()), fmt).date().isoformat()
            except ValueError:
                pass
        return None
    if m := re.match(r"(\d{1,2})/(\d{1,2})/(\d{2}|\d{4})$", s):  # month/day/year, as SuccessFactors shows it
        a, b, y = int(m[1]), int(m[2]), int(m[3])
        mo, day = (b, a) if a > 12 else (a, b)  # day/month sites: first number can't be a month
        try:
            return dt.date(y + 2000 if y < 100 else y, mo, day).isoformat()
        except ValueError:
            return None
    return None


def http_get(target):
    """Return (status code, body). curl first; the macOS curl can't make a TLS connection to some sites
    (Avature), so when it gets no response at all (000) fall back to Python's urllib."""
    r = subprocess.run(["curl", "-sL", "-m", "30", "-A", "Mozilla/5.0", "-w", "\n%{http_code}", target],
                       capture_output=True, text=True)
    body, _, code = r.stdout.rpartition("\n")
    if code != "000":
        return code, body
    try:
        req = urllib.request.Request(target, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            return str(resp.status), resp.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        return str(e.code), ""
    except Exception:
        return "000", ""


def lookup_date(job):
    """job = (ats_type, url). Return (cacheable, 'YYYY-MM-DD' or None). Not cacheable = try again next run."""
    ats, url = job
    for attempt in range(3):
        try:
            code, body = http_get(workday_api_url(url) if ats == "workday" else url)
            if code == "200":
                if ats == "workday":
                    return True, json.loads(body).get("jobPostingInfo", {}).get("startDate") or None
                for pat in PAGE_DATE_ATS[ats]:
                    if m := re.search(pat, body):
                        return True, to_iso_date(m.group(1))
                return True, None  # page has no date
            if code in ("404", "410"):
                return True, None  # job was taken down
            if code != "429":
                return False, None  # e.g. 403: the site won't serve us
        except (ValueError, OSError, IndexError):
            return False, None
        time.sleep(5 * (attempt + 1))  # 429: throttled, back off
    return False, None


def sf_api_date(url):
    """SuccessFactors job -> (cacheable, 'YYYY-MM-DD' or None) from the site's own job search API.
    Some sites (HCLTech, ...) show no date on the job page, but the page has the job's id and the search API
    returns that job's start date ('unifiedStandardStart', month/day/year). The site's RSS feed is no use:
    its date is the day the job was refreshed, not the day it was posted."""
    host = urlparse(url).netloc
    code, page = http_get(url)
    if code in ("404", "410"):
        return True, None
    m = re.search(r"jobID\s*:\s*'(\d+)(?:\\x2D([A-Za-z_]+))?", page)
    if code != "200" or not m:
        return False, None
    job_id, locale = m.group(1), m.group(2) or "en_US"
    payload = json.dumps({"locale": locale, "pageNumber": 0, "keywords": job_id, "location": "", "facetFilters": {}})
    r = subprocess.run(["curl", "-sL", "-m", "30", "-A", "Mozilla/5.0", "-H", "Content-Type: application/json",
                        "-d", payload, f"https://{host}/services/recruiting/v1/jobs"], capture_output=True, text=True)
    if not r.stdout:
        return False, None  # no answer: try again next run
    try:
        hits = json.loads(r.stdout).get("jobSearchResult", [])
    except ValueError:
        return True, None  # an error page: this site has no such API
    for h in hits:
        h = h["response"]
        if h.get("id") == job_id and h.get("unifiedStandardStart"):
            return True, to_iso_date(h["unifiedStandardStart"])
    return True, None


def fill_from_sf_api(d, cache):
    """SuccessFactors jobs on sites whose job pages carry no date (the page lookup cached 'no date' for some of
    their jobs): ask the site's search API for each job's start date. Tried once per job (key 'sfapi:<url>')."""
    sf = d["ats_type"].eq("successfactors") & d["posted_at"].eq("")
    hosts = {urlparse(u).netloc for u in d.loc[sf, "url"] if u in cache and cache[u] is None}
    todo = [u for u in d.loc[sf, "url"] if urlparse(u).netloc in hosts and "sfapi:" + u not in cache]
    if not todo:
        return
    print(f"Looking up posting dates for {len(todo)} SuccessFactors jobs from their site's search API ...", flush=True)
    pool = ThreadPoolExecutor(max_workers=8)
    found = 0
    try:
        for n, (u, (ok, day)) in enumerate(zip(todo, pool.map(sf_api_date, todo)), 1):
            if ok:
                cache["sfapi:" + u] = day or ""
                if day:
                    cache[u] = day
                    found += 1
            if n % 500 == 0:
                print(f"  {n}/{len(todo)}", flush=True)
                DATES_CACHE.write_text(json.dumps(cache))
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
        DATES_CACHE.write_text(json.dumps(cache))
    print(f"  {found} of {len(todo)} now have a date", flush=True)


def google_date(url):
    """Google careers job -> (cacheable, 'YYYY-MM-DD' or None). The page shows no date, but its embedded job data
    (the first AF_initDataCallback block) ends with three [epoch_seconds, nanos] stamps; the first is when Google
    published the job (the other two are the same moment or seconds later)."""
    code, page = http_get(url)
    if code in ("404", "410"):
        return True, None
    if code != "200":
        return False, None
    start = page.find("key: 'ds:0'")
    block = page[start:page.find("AF_initDataCallback", start + 10)] if start >= 0 else ""
    m = re.search(r"\[(1[5-9]\d{8}),\d+\],\[1[5-9]\d{8},\d+\],\[1[5-9]\d{8}", block)
    return True, dt.datetime.fromtimestamp(int(m.group(1)), dt.timezone.utc).date().isoformat() if m else None


def fill_from_google(d, cache):
    """Google jobs have no posting date in the dataset: read it from each job's own page (once per job)."""
    g = d["ats_type"].eq("google") & d["posted_at"].eq("")
    todo = [u for u in d.loc[g, "url"] if u not in cache]
    if todo:
        print(f"Looking up posting dates for {len(todo)} Google jobs ...", flush=True)
        with ThreadPoolExecutor(max_workers=4) as pool:
            for u, (ok, day) in zip(todo, pool.map(google_date, todo)):
                if ok:
                    cache[u] = day
    d.loc[g, "posted_at"] = d.loc[g, "url"].map(lambda u: cache.get(u) or "")


def fill_from_jobvite(d, cache):
    """Jobvite job pages show no date, but each company's XML feed (one request per company) lists every open job
    with its posting date. Jobs no longer in the feed were taken down and stay n/a."""
    jv = d["ats_type"].eq("jobvite") & d["posted_at"].eq("")
    d.loc[jv, "posted_at"] = d.loc[jv, "url"].map(lambda u: cache.get(u) or "")
    jv &= d["posted_at"].eq("") & ~d["url"].isin(cache)
    slugs = sorted({urlparse(u).path.split("/")[1] for u in d.loc[jv, "url"] if urlparse(u).netloc == "jobs.jobvite.com"})
    if not slugs:
        return

    def feed(slug):
        _, page = http_get(f"https://jobs.jobvite.com/{slug}/jobs")
        m = re.search(r"CompanyId\(\)\s*\{\s*return\s*'([^']+)'", page)
        if not m:
            return slug, None
        code, xml = http_get(f"https://jobs.jobvite.com/CompanyJobs/Xml.aspx?c={m.group(1)}")
        if code != "200":
            return slug, None
        return slug, {j: to_iso_date(day) for j, day in re.findall(r"<job><id>([^<]+)</id>.*?<date>([^<]*)</date>", xml, re.S)}

    with ThreadPoolExecutor(max_workers=8) as pool:
        feeds = dict(pool.map(feed, slugs))
    for i in d.index[jv]:
        u = d.at[i, "url"]
        parts = urlparse(u).path.split("/")
        jobs = feeds.get(parts[1] if len(parts) > 1 else "")
        if jobs is None:
            continue  # feed unavailable: try again next run
        day = jobs.get(parts[-1])
        cache[u] = day
        if day:
            d.at[i, "posted_at"] = day


def rss_day(item):
    """Day of an RSS item's <pubDate> ('Thu, 03 Dec 2026 09:00:00 Z'), None if unreadable."""
    m = re.search(r"<pubDate>\s*([^<]+?)\s*</pubDate>", item)
    if not m:
        return None
    try:
        return email.utils.parsedate_to_datetime(m.group(1).replace(" Z", " GMT")).date().isoformat()
    except (TypeError, ValueError):
        return None


def fill_from_pageup(d, cache):
    """PageUp job pages show no date, but the employer's RSS feed (one request per employer) lists every open job
    with its <pubDate>. Jobs no longer in the feed were taken down and stay n/a. (Taleo Business Edition has such a
    feed too, but its pubDate is the last refresh, later than the dataset's posting date, so it is not used.)"""
    todo = d["ats_type"].eq("pageup") & d["posted_at"].eq("")
    d.loc[todo, "posted_at"] = d.loc[todo, "url"].map(lambda u: cache.get(u) or "")
    todo &= d["posted_at"].eq("") & ~d["url"].isin(cache)
    keys = {}
    for i in d.index[todo]:
        u = urlparse(d.at[i, "url"])
        if m := re.match(r"(.*/cw/[^/]+)/job/(\d+)", u.path):
            keys[i] = (f"{u.scheme}://{u.netloc}{m.group(1)}/rss", m.group(2))
    feeds_wanted = sorted({k[0] for k in keys.values()})
    if not feeds_wanted:
        return

    def feed(url):
        code, xml = http_get(url)
        if code != "200":
            return url, None
        days = {}
        for item in re.findall(r"<item>.*?</item>", xml, re.S):
            if m := re.search(r"/job/(\d+)", item):
                days[m.group(1)] = rss_day(item)
        return url, days

    with ThreadPoolExecutor(max_workers=8) as pool:
        feeds = dict(pool.map(feed, feeds_wanted))
    for i, (feed_url, job) in keys.items():
        if feeds.get(feed_url) is None:
            continue  # feed unavailable: try again next run
        day = feeds[feed_url].get(job)
        cache[d.at[i, "url"]] = day
        if day:
            d.at[i, "posted_at"] = day


# The dataset's very first load (before this day) listed everything that was already open, so a job's "first seen" day
# only means something from this day on.
FIRST_SEEN_FROM = "2026-11-18"


def drop_closed(d, cache):
    """Jobvite: a job that is not in its company's XML feed any more was taken down (cached without a date, see
    fill_from_jobvite). No other ATS is checked: looking at every job's page takes too long."""
    closed = d["ats_type"].eq("jobvite") & d["url"].map(lambda u: u in cache and cache[u] is None)
    if closed.any():
        print(f"  leaving out {int(closed.sum())} jobs gone from their Jobvite feed", flush=True)
    return d[~closed]


# ---------------------------------------------------------------- closed jobs without a date
# A job that is still "n/a" at the end (no date from the dataset, its page, a feed or first-seen) is checked: if the
# employer closed it, it is left out. Only these jobs are looked at, so it stays quick; the result is cached
# ('closed:<url>': '1' closed, '0:<day checked>' open) and an open job is looked at again after CLOSED_RECHECK_DAYS.
CLOSED_RECHECK_DAYS = 14
CLOSED_BUDGET = 300  # seconds per run spent on these checks; unchecked jobs are done in the next run
# page says so (matched in the lower-cased page)
CLOSED_TEXT = {
    "successfactors": ("errorpage/?errortype", "not available at this time", "this position has been filled"),
    "zoho_recruit": ("this job posting is no longer available",),
    "taleo": ("this job has moved or is no longer available",),
}
# the page answers 404/410 for a closed job (also checked for the ATSs above)
CLOSED_STATUS = {"manatal", "personio", "pinpoint", "recruiterbox", "jibe", "meta"}
_workday_slots = threading.Semaphore(3)  # Workday throttles harder than other sites


def _closed_by_status(code):
    return (True, True) if code in ("404", "410") else ((True, False) if code == "200" else (False, False))


def closed_page(ats, url):
    """(cacheable, is the job closed?) from the job page itself."""
    code, page = http_get(url)
    if code in ("404", "410"):
        return True, True
    if code != "200":
        return False, False
    if ats == "pinpoint":  # a closed job redirects to the company's job list
        r = subprocess.run(["curl", "-sL", "-m", "30", "-A", "Mozilla/5.0", "-o", "/dev/null", "-w", "%{url_effective}", url],
                           capture_output=True, text=True)
        return True, bool(r.stdout) and "/postings/" not in urlparse(r.stdout).path
    low = page.lower()
    if ats not in ("successfactors", "phenom"):  # match what the visitor reads, not scripts and attributes
        low = re.sub(r"<[^>]+>", " ", re.sub(r"<(script|style).*?</\1>", " ", low, flags=re.S))
    return True, any(m in low for m in CLOSED_TEXT.get(ats, ()))


def closed_google(url):
    """A job Google took down still loads a page, but its job data (the first AF_initDataCallback block) is empty."""
    code, page = http_get(url)
    if code in ("404", "410"):
        return True, True
    if code != "200":
        return False, False
    return True, "key: 'ds:0', hash: '1', data:[]" in page


def closed_workday(url):
    try:
        api = workday_api_url(url)
    except ValueError:
        return True, False
    with _workday_slots:
        for attempt in range(3):
            code, _ = http_get(api)
            if code != "429":
                return _closed_by_status(code)
            time.sleep(5 * (attempt + 1))
    return False, False


CLOSED_CHECK = {"google": closed_google, "workday": closed_workday}
for _a in set(CLOSED_TEXT) | CLOSED_STATUS:
    CLOSED_CHECK.setdefault(_a, lambda url, a=_a: closed_page(a, url))


def drop_closed_undated(d):
    """Leave out jobs with no date that are closed (see above)."""
    cache = json.loads(DATES_CACHE.read_text()) if DATES_CACHE.exists() else {}
    today = dt.date.today()
    stale = (today - dt.timedelta(days=CLOSED_RECHECK_DAYS)).isoformat()
    check = d["ats_type"].isin(CLOSED_CHECK) & d["posted_at"].isna()
    todo = []
    for a, u in zip(d.loc[check, "ats_type"], d.loc[check, "url"]):
        v = cache.get("closed:" + u)
        if v is None:
            todo.append((0, a == "workday", a, u))
        elif v != "1" and v[2:] < stale:
            todo.append((1, a == "workday", a, u))
    todo = [t[2:] for t in sorted(todo)]  # never checked first, slow Workday last
    if todo:
        print(f"Checking {len(todo)} undated jobs for closed ones ...", flush=True)
        deadline = time.time() + CLOSED_BUDGET
        pool = ThreadPoolExecutor(max_workers=8)
        done = 0
        try:
            for n in range(0, len(todo), 200):
                if time.time() > deadline:
                    print(f"  time budget used up: {len(todo) - done} jobs are checked in the next run", flush=True)
                    break
                batch = todo[n:n + 200]
                for (a, u), (ok, closed) in zip(batch, pool.map(lambda j: CLOSED_CHECK[j[0]](j[1]), batch)):
                    if ok:
                        cache["closed:" + u] = "1" if closed else f"0:{today.isoformat()}"
                done += len(batch)
                print(f"  {done}/{len(todo)}", flush=True)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
            DATES_CACHE.write_text(json.dumps(cache))
    closed = check & d["url"].map(lambda u: cache.get("closed:" + u) == "1")
    if closed.any():
        print(f"  leaving out {int(closed.sum())} closed jobs with no date", flush=True)
    return d[~closed]


def fill_posted_dates(d):
    cache = json.loads(DATES_CACHE.read_text()) if DATES_CACHE.exists() else {}
    override = d["ats_type"].isin(OVERRIDE_DATE_ATS)
    undated = d["ats_type"].isin(PAGE_DATE_ATS) & ((d["posted_at"] == "") | override)
    todo = [(a, u) for a, u in zip(d.loc[undated, "ats_type"], d.loc[undated, "url"]) if u not in cache]
    if todo:
        print(f"Looking up posting dates for {len(todo)} jobs from their own pages "
              f"(first run is slow; results are cached) ...", flush=True)
        pool = ThreadPoolExecutor(max_workers=8)
        try:
            for n, ((_, u), (ok, date)) in enumerate(zip(todo, pool.map(lookup_date, todo)), 1):
                if ok:
                    cache[u] = date
                if n % 500 == 0:
                    print(f"  {n}/{len(todo)}", flush=True)
                    DATES_CACHE.write_text(json.dumps(cache))
        finally:  # also on Ctrl-C: stop quickly and keep what we have
            pool.shutdown(wait=False, cancel_futures=True)
            DATES_CACHE.write_text(json.dumps(cache))
    fill_from_sf_api(d, cache)
    fill_from_jobvite(d, cache)
    fill_from_pageup(d, cache)
    fill_from_google(d, cache)
    page = d.loc[undated, "url"].map(cache).fillna("")
    d.loc[undated, "posted_at"] = page.where(page != "", d.loc[undated, "posted_at"])
    d = drop_closed(d, cache)
    DATES_CACHE.write_text(json.dumps(cache))
    return d


WDLOC_BUDGET = 300  # seconds for the Workday API location lookups below; what is left is done in the next run


def parse_wd_location(info):
    """Workday jobPostingInfo -> (in India?, location text). The text is what the page shows; 'India' is added when the
    job is in India but the text does not say so (Workday shows just 'Bengaluru')."""
    locs = [info.get("location")] + list(info.get("additionalLocations") or [])
    text = "; ".join(x for x in locs if x)
    country = ((info.get("country") or {}).get("descriptor") or "").lower()
    india = country == "india" or bool(re.search(r"\bindia\b", text.lower())) or bool(job_cities(text))
    if india and "india" not in text.lower():
        text += ", India"
    return india, text


def workday_location(url):
    """Return (cacheable, '' | location text if in India | None if not in India)."""
    for attempt in range(3):
        code, body = http_get(workday_api_url(url))
        if code == "200":
            try:
                india, text = parse_wd_location(json.loads(body).get("jobPostingInfo", {}))
            except (ValueError, AttributeError):
                return False, None
            return True, (text if india else None)
        if code in ("404", "410"):
            return True, None  # taken down
        if code != "429":
            return False, None
        time.sleep(5 * (attempt + 1))
    return False, None


def workday_slug_location(url):
    """Workday job links are .../job/<place>/<title>_<id>: the place (e.g. 'Bengaluru') is in the link itself.
    -> (place text, True if it is in India)."""
    parts = [x for x in urlparse(url).path.split("/") if x]
    if "job" not in parts or len(parts) < parts.index("job") + 3:
        return "", False
    text = parts[parts.index("job") + 1].replace("-", " ").strip()
    india = bool(re.search(r"\bindia\b", text.lower())) or bool(job_cities(text))
    return text, india


def fill_workday_locations(d):
    """The dataset has no location for many Workday jobs (most of Accenture's: ww=3). The job's link has the place
    ('.../job/Bengaluru/...'): a known Indian city -> an India job with that location. Any other place: ask the job's own
    API once (cached as 'wdloc:<url>'; Workday throttles, so there is a time budget): in India -> India job; elsewhere ->
    left out; no answer -> stays 'location not given' and is tried again next run."""
    if "ww" not in d:
        return d
    cache = json.loads(DATES_CACHE.read_text()) if DATES_CACHE.exists() else {}
    cand = d["ats_type"].eq("workday") & d["ww"].astype(str).eq("3")
    slug = {u: workday_slug_location(u) for u in d.loc[cand, "url"]}
    from_link = cand & d["url"].map(lambda u: slug.get(u, ("", False))[1])
    d.loc[from_link, "location"] = d.loc[from_link, "url"].map(
        lambda u: slug[u][0] + ("" if "india" in slug[u][0].lower() else ", India"))
    d.loc[from_link, "ww"] = 0
    print(f"Workday jobs without a dataset location: {int(from_link.sum())} found in India from the link", flush=True)
    cand = cand & ~from_link
    todo = [u for u in d.loc[cand, "url"] if "wdloc:" + u not in cache]
    if todo:
        print(f"  asking Workday's API for the other {len(todo)} ...", flush=True)
        deadline = time.time() + WDLOC_BUDGET
        pool = ThreadPoolExecutor(max_workers=8)
        done = 0
        try:
            for n in range(0, len(todo), 100):
                if time.time() > deadline:
                    print(f"  time budget used up: {len(todo) - done} jobs are looked up in the next run", flush=True)
                    break
                batch = todo[n:n + 100]
                for u, (ok, text) in zip(batch, pool.map(workday_location, batch)):
                    if ok:
                        cache["wdloc:" + u] = text or ""
                done += len(batch)
                print(f"  {done}/{len(todo)}", flush=True)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
            DATES_CACHE.write_text(json.dumps(cache))
    got = d["url"].map(lambda u: cache.get("wdloc:" + u))
    found = cand & got.notna() & got.ne("")
    d.loc[found, "location"] = got[found]
    d.loc[found, "ww"] = 0
    out = cand & got.eq("")
    print(f"  from the API: {int(found.sum())} in India, {int(out.sum())} elsewhere (left out), "
          f"{int((cand & got.isna()).sum())} not looked up yet", flush=True)
    return d[~out]


# ATSs whose job page names the place when the dataset has none: SuccessFactors sites that redirect to the employer's
# career site (schema.org markup: HSBC, Capgemini) or show "City:" / "State/Province:" (Wipro), Phenom (JSON-LD) and
# Avature (the list of places under the title, e.g. Deloitte US). The other ATSs with no dataset location (manatal,
# zoho_recruit, teamtailor, ...) show none on the page either.
PAGE_LOC_ATS = {"successfactors", "phenom", "avature"}
INDIA_STATES = re.compile(
    r"\b(andhra pradesh|arunachal pradesh|assam|bihar|chhattisgarh|goa|gujarat|haryana|himachal pradesh|jharkhand|karnataka|"
    r"kerala|madhya pradesh|maharashtra|manipur|meghalaya|mizoram|nagaland|odisha|orissa|rajasthan|sikkim|tamil nadu|"
    r"telangana|tripura|uttar pradesh|uttarakhand|west bengal|jammu and kashmir|ladakh|puducherry|pondicherry|"
    r"andaman and nicobar)\b")
PLOC_BUDGET = 300  # seconds for these page lookups per run; what is left is done in the next run


def page_location(body):
    """A job page -> (place text, countries joined by ';') from its JSON-LD jobLocation, schema.org itemprop markup,
    labelled 'City:' / 'State/Province:' / 'Country/Region:' fields or Avature's list of places under the title.
    ('', '') when the page names no place."""
    found = []  # (locality, region, country) of each place

    def add(locality, region, country):
        place = tuple(htmllib.unescape(p).strip() if isinstance(p, str) else "" for p in (locality, region, country))
        if any(place):
            found.append(place)

    for m in re.finditer(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', body, re.S):
        try:
            blocks = json.loads(m.group(1), strict=False)
        except ValueError:
            continue
        for b in blocks if isinstance(blocks, list) else [blocks]:
            locs = b.get("jobLocation") or [] if isinstance(b, dict) else []
            for loc in locs if isinstance(locs, list) else [locs]:
                a = (loc or {}).get("address") if isinstance(loc, dict) else None
                if isinstance(a, dict):
                    c = a.get("addressCountry")
                    add(a.get("addressLocality"), a.get("addressRegion"), c.get("name") if isinstance(c, dict) else c)
    if not found:
        add(*(m.group(1) if (m := re.search(rf'itemprop="{k}"\s+content="([^"]*)"', body)) else ""
              for k in ("addressLocality", "addressRegion", "addressCountry")))
    if not found:
        add(*(m.group(1) if (m := re.search(rf'>\s*{lab}:?\s*</span>\s*<span[^>]*>\s*([^<]+?)\s*</span>', body)) else ""
              for lab in ("City", "State/Province", "Country/Region")))
    if not found:
        for block in re.findall(r'article__header--locations[^>]*>(.*?)</div>\s*</div>', body, re.S):
            for p in re.findall(r'<p class="paragraph">\s*([^<]+?)\s*</p>', block):
                add(p, "", "")
    if not found:
        return "", ""
    return ("; ".join(", ".join(dict.fromkeys(p for p in place if p)) for place in found),
            ";".join(dict.fromkeys(place[2] for place in found if place[2])))


def page_location_lookup(url):
    """-> (cacheable, [place text, country]); a job that was taken down has no place."""
    code, body = http_get(url)
    if code in ("404", "410"):
        return True, ["", ""]
    if code != "200":
        return False, None
    return True, list(page_location(body))


def fill_page_locations(d):
    """Jobs the dataset gives no location for (ww=3) on the ATSs of PAGE_LOC_ATS: read the place from the job's own page
    (cached as 'ploc:<url>'; once per job, with a time budget). A place in India -> an India job with that location. A
    place that nothing ties to India (no Indian city or state, no India / IN) -> left out: the job is somewhere else."""
    if "ww" not in d:
        return d
    cache = json.loads(DATES_CACHE.read_text()) if DATES_CACHE.exists() else {}
    cand = d["ats_type"].isin(PAGE_LOC_ATS) & d["ww"].astype(str).eq("3") & d["location"].eq("")
    todo = [u for u in d.loc[cand, "url"] if "ploc:" + u not in cache]
    if todo:
        print(f"Looking up the location of {len(todo)} jobs from their own pages ...", flush=True)
        deadline = time.time() + PLOC_BUDGET
        pool = ThreadPoolExecutor(max_workers=8)
        done = 0
        try:
            for n in range(0, len(todo), 100):
                if time.time() > deadline:
                    print(f"  time budget used up: {len(todo) - done} jobs are looked up in the next run", flush=True)
                    break
                batch = todo[n:n + 100]
                for u, (ok, place) in zip(batch, pool.map(page_location_lookup, batch)):
                    if ok:
                        cache["ploc:" + u] = place
                done += len(batch)
                print(f"  {done}/{len(todo)}", flush=True)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
            DATES_CACHE.write_text(json.dumps(cache))
    got = d["url"].map(lambda u: cache.get("ploc:" + u) or ["", ""])
    text, country = got.map(lambda g: g[0]), got.map(lambda g: g[1])
    named = cand & text.ne("")
    india = named & (text.map(lambda t: bool(re.search(r"\bindia\b", t.lower()) or INDIA_STATES.search(t.lower())
                                             or job_cities(t)))
                     | country.map(lambda c: any(x.strip().upper() in ("IN", "IND", "INDIA") for x in c.split(";"))))
    elsewhere = named & ~india
    d.loc[india, "location"] = [t + ("" if re.search(r"\bindia\b", t.lower()) else ", India") for t in text[india]]
    d.loc[india, "ww"] = 0
    print(f"  page locations: {int(india.sum())} in India, {int(elsewhere.sum())} elsewhere (left out), "
          f"{int((cand & ~named).sum())} with none", flush=True)
    return d[~elsewhere]


def place_from_text(d):
    """Jobs the dataset gives no location for (ww=3), once Workday's are resolved: look for the place elsewhere.
    A known Indian city in the title -> an India job at that city. India or an Indian city named in the description ->
    kept, with that place shown (tagged 'India named in the description'). Everything else stays 'location not given':
    it is not dropped, because some ATSs (manatal, zoho_recruit, ...) have no location anywhere, not even on the job page."""
    if "ww" not in d:
        return d
    no_loc = d["ww"].astype(str).eq("3") & d["location"].eq("")
    if not no_loc.any():
        return d
    tc = d["title"].map(job_cities)
    in_title = no_loc & tc.map(bool)
    d.loc[in_title, "location"] = tc[in_title].map(lambda c: ", ".join(c) + ", India")
    d.loc[in_title, "ww"] = 0
    still = no_loc & ~in_title
    place = d["desc_place"].astype(str).str.strip() if "desc_place" in d else pd.Series("", index=d.index)
    in_desc = still & place.ne("")
    d.loc[in_desc, "location"] = place[in_desc].str.title() + " (named in the description)"
    d["india_desc"] = in_desc.astype(int)
    print(f"Jobs with no location: {int(in_title.sum())} India (city in the title), {int(in_desc.sum())} India named in the "
          f"description, {int((still & ~in_desc).sum())} still unknown", flush=True)
    return d


SNAPSHOT = (folder / "snapshot.txt").read_text().strip()  # manifest generated_at
KEYS = list(KW)
d = pd.read_parquet(folder / "india_raw.parquet").fillna("")
d = d.drop_duplicates(subset=["url"]).copy()
if not cli.skip_page_dates:
    d = fill_posted_dates(d)
# ISO8601: the ATSs mix formats (Z / +00:00 / -04:00 / no timezone / fractional seconds); without it pandas 3
# guesses one format from the first row and turns every row in another format into NaT (shown as n/a).
# No posting date anywhere (manatal, jazzhr, ...): use the day the dataset first listed the job (its `uuid` is a UUIDv7
# stamped then), shown as "first seen". The dataset's very first load (before FIRST_SEEN_FROM) listed everything that
# was already open, so that day says nothing; those jobs stay n/a.
d["fs"] = 0
if "first_seen" in d:
    fs = d["posted_at"].eq("") & d["first_seen"].ge(FIRST_SEEN_FROM)
    d.loc[fs, "posted_at"] = d.loc[fs, "first_seen"]
    d.loc[fs, "fs"] = 1
d["posted_at"] = pd.to_datetime(d["posted_at"], errors="coerce", utc=True, format="ISO8601")
d.loc[d.posted_at.dt.year < 2000, "posted_at"] = pd.NaT
# a date found from the job's page can be older than the dataset's (or the dataset had none): drop what is too old
d = d[~(d.posted_at < pd.Timestamp.now(tz="UTC").normalize() - pd.Timedelta(days=MAX_AGE_DAYS))]
if not cli.skip_page_dates:
    d = fill_workday_locations(d)
    d = fill_page_locations(d)
d = place_from_text(d)
if not cli.skip_page_dates:
    d = drop_closed_undated(d)

rows = []
for r in d.to_dict("records"):
    tk = [LABEL.get(k, k) for k in KEYS if r[k + "_t"]]
    dk = [LABEL.get(k, k) for k in KEYS if r[k + "_d"] and not r[k + "_t"]]
    listed = str(r["is_remote"]).strip().lower() in ("true", "1", "1.0", "yes") or bool(r["loc_remote"])
    w = []
    if listed: w.append("L")
    if r["desc_remote_strong"]: w.append("D")
    if r["desc_remote_any"] and not listed and not r["desc_remote_strong"]: w.append("M")
    if r["loc_hybrid"] or r["desc_hybrid"]: w.append("H")
    ww = int(r.get("ww") or 0)
    if ww == 1: w.append("W")
    if ww == 2: w.append("U")
    if ww == 3: w.append("N")
    if r.get("india_desc"): w.append("I")
    pa = r["posted_at"]
    rows.append({
        "t": int(pa.timestamp() * 1000) if pd.notna(pa) else None,
        "fs": int(r["fs"]) if pd.notna(pa) else 0,
        "m": "title" if tk else "description",
        "tk": tk, "dk": dk, "w": w, "ww": ww,
        "ats": r["ats_type"], "company": r["company"], "title": r["title"],
        "loc": r["location"], "url": r["apply_url"] or r["url"],
        "city": job_cities(r["location"]),
    })
data = json.dumps(rows, ensure_ascii=False).replace("</", "<\\/")

html = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title>
<style>
:root{--bg:#0f172a;--card:#1e293b;--fg:#e2e8f0;--mut:#94a3b8;--acc:#3b82f6;--bd:#334155}
*{box-sizing:border-box}body{margin:0;font:14px system-ui,sans-serif;background:var(--bg);color:var(--fg)}
header{padding:16px 20px;border-bottom:1px solid var(--bd)}h1{margin:0 0 4px;font-size:18px}
.sub{color:var(--mut);font-size:12px}
.bar{display:flex;flex-wrap:wrap;gap:8px;padding:12px 20px;background:var(--card);border-bottom:1px solid var(--bd);align-items:center}
.chips{display:flex;gap:6px;flex-wrap:wrap}
.chip{padding:6px 12px;border:1px solid var(--bd);border-radius:999px;background:transparent;color:var(--fg);cursor:pointer}
.chip.on{background:var(--acc);border-color:var(--acc);color:#fff}
input,select{background:var(--bg);color:var(--fg);border:1px solid var(--bd);border-radius:6px;padding:6px 8px}
label{color:var(--mut);font-size:12px;display:flex;align-items:center;gap:4px}
.stat{padding:8px 20px;color:var(--mut)}
table{width:100%;border-collapse:collapse}th,td{padding:8px 12px;text-align:left;border-bottom:1px solid var(--bd);vertical-align:top}
th{position:sticky;top:0;background:var(--card);cursor:pointer;user-select:none;white-space:nowrap}
tr:hover td{background:#16213a}a{color:#60a5fa;text-decoration:none}a:hover{text-decoration:underline}
.tag{display:inline-block;padding:1px 7px;border-radius:4px;background:#0b3b6e;font-size:11px;margin:1px}
.mut{color:var(--mut)}.dtag{background:#3a2e0b}.wtag{background:#0b3a2a}
</style></head><body>
<header><h1>__H1__</h1>
<div class="sub">Keywords: __KEYWORDS__, searched in job title and job description. Blue tag = found in title, amber tag = found in description only. Source: Stapply hosted dataset, snapshot <span id="snap"></span>. Report generated __GENERATED__. Dates are the posting date reported by the ATS; many ATSs (Workday, SuccessFactors) don't report one.</div></header>
<div class="bar">
 <div class="chips" id="days"></div>
 <label>Relative to
  <select id="ref"><option value="snap">snapshot time</option><option value="now">my current time</option></select></label>
 <label><input type="checkbox" id="undated" checked> include undated</label>
 <select id="match"><option value="">Title + description</option><option value="title">Title matches</option><option value="description">Description-only</option></select>
 <select id="work" title="Work mode">
  <option value="">Any work mode</option>
  <option value="remote">Remote: any signal (listed or description)</option>
  <option value="L">Remote: listed (ATS flag / location)</option>
  <option value="D">Remote: stated in description</option>
  <option value="mention">Mentions "remote" anywhere</option>
  <option value="H">Hybrid</option>
  <option value="none">No remote signal (on-site)</option>
 </select>
 <select id="scope" title="Where the job is">
  <option value="">All (India, remote, no location)</option>
  <option value="in">India (listed place)</option>
  <option value="ww">Remote: worldwide / global / APAC</option>
  <option value="un">Remote: no country given</option>
  <option value="no">No location given (India or remote in text)</option>
 </select>
 <select id="topic"><option value="">All topics</option></select>
 <select id="city" title="City (from the job's location text)"><option value="">All cities</option></select>
 <select id="ats"><option value="">All ATS</option></select>
 <select id="company" title="Company (type a letter to jump)"><option value="">All companies</option></select>
 <input id="q" placeholder="Search title / company / location" size="32">
 <button class="chip" id="reset">Reset</button>
</div>
<div class="stat" id="stat"></div>
<table><thead><tr>
 <th data-k="t">Posted</th><th data-k="title">Title</th><th data-k="company">Company</th>
 <th data-k="loc">Location</th><th data-k="m">Matched on</th><th>Work mode</th><th data-k="ats">ATS</th></tr></thead>
<tbody id="body"></tbody></table>
<div id="end" class="stat" style="text-align:center"></div>
<script>
const DATA=__DATA__;
const SNAP=new Date("__SNAP__");
const IST=5.5*3600e3, DAY=864e5;
const OPTS=[["Today","today"],["1 day",1],["2 days",2],["3 days",3],["7 days",7],["14 days",14]];
let days=14, sortK="t", sortDir=-1;
const $=id=>document.getElementById(id);
$("snap").textContent=SNAP.toISOString().slice(0,16).replace("T"," ")+" UTC";
function ref(){return $("ref").value==="now"?Date.now():SNAP.getTime()}
function cutoff(){
  if(days===0)return -Infinity;
  const r=ref();
  if(days==="today")return Math.floor((r+IST)/DAY)*DAY-IST; // start of IST calendar day
  return r-days*DAY;
}
function fill(sel,vals){[...new Set(vals)].filter(Boolean).sort().forEach(v=>{const o=document.createElement("option");o.value=o.textContent=v;sel.appendChild(o)})}
fill($("topic"),DATA.flatMap(r=>[...r.tk,...r.dk]));
fill($("ats"),DATA.map(r=>r.ats));
const co={};DATA.forEach(r=>co[r.company]=(co[r.company]||0)+1);
const coOpt={},ciOpt={};
Object.keys(co).sort((a,b)=>a.localeCompare(b)).forEach(c=>{const o=document.createElement("option");
  o.value=c;o.textContent=c+" ("+co[c]+")";$("company").appendChild(o);coOpt[c]=o});
const NOCITY="__none__",cc={};DATA.forEach(r=>(r.city.length?r.city:[NOCITY]).forEach(c=>cc[c]=(cc[c]||0)+1));
const cityLabel=c=>c===NOCITY?"No city given (e.g. just India)":c;
Object.keys(cc).sort((a,b)=>a===NOCITY?1:b===NOCITY?-1:cc[b]-cc[a]).forEach(c=>{const o=document.createElement("option");
  o.value=c;o.textContent=cityLabel(c)+" ("+cc[c]+")";$("city").appendChild(o);ciOpt[c]=o});
$("days").innerHTML=OPTS.map(([l,v])=>`<button class="chip${v===days?" on":""}" data-v="${v}">${l}</button>`).join("");
$("days").onclick=e=>{const b=e.target.closest("button");if(!b)return;days=b.dataset.v==="today"?"today":+b.dataset.v;
  [...$("days").children].forEach(c=>c.classList.toggle("on",c===b));render()};
let tm;const deb=()=>{clearTimeout(tm);tm=setTimeout(render,200)};
["ref","undated","match","work","scope","topic","city","ats","company"].forEach(i=>$(i).addEventListener("input",render));
$("q").addEventListener("input",deb);
$("reset").onclick=()=>{days=14;$("q").value="";$("topic").value="";$("city").value="";$("ats").value="";$("company").value="";$("match").value="";$("work").value="";$("scope").value="";$("undated").checked=true;$("ref").value="snap";
  [...$("days").children].forEach(c=>c.classList.toggle("on",c.dataset.v==="14"));render()};
document.querySelectorAll("th").forEach(th=>th.onclick=()=>{const k=th.dataset.k;sortDir=sortK===k?-sortDir:(k==="t"?-1:1);sortK=k;render()});
const esc=s=>String(s).replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
function fmt(t,fs){if(t==null)return'<span class="mut">n/a</span>';
  const n=Math.floor((ref()+IST)/DAY)-Math.floor((t+IST)/DAY),rel=n===0?"today":n===1?"yesterday":n>1?n+" days ago":"";
  return new Date(t+IST).toISOString().slice(0,10)+(rel?` <span class="mut">${rel}</span>`:"")+(fs===1?' <span class="mut" title="The ATS gives no posting date; this is the day the job was first listed">(first seen)</span>':"")}
// skip = a facet ("company"/"city") to leave out, so its dropdown counts reflect all the *other* active filters
function render(){
  const c=cutoff(),sc=$("scope").value,wm=$("work").value,mt=$("match").value,top=$("topic").value,city=$("city").value,ats=$("ats").value,comp=$("company").value,q=$("q").value.toLowerCase(),und=$("undated").checked,r=ref();
  const pass=(x,skip)=>{
    if(x.t==null){if(!und)return false}
    else if(x.t<c||x.t>r+DAY)return false;
    if(mt&&x.m!==mt)return false;
    if(sc&&x.ww!==({in:0,ww:1,un:2,no:3})[sc])return false;
    if(wm){const w=x.w,rem=w.includes("L")||w.includes("D")||w.includes("W");
      if(wm==="remote"&&!rem)return false;
      if(wm==="mention"&&!(rem||w.includes("M")))return false;
      if(wm==="none"&&(rem||w.includes("M")))return false;
      if(["L","D","H"].includes(wm)&&!w.includes(wm))return false}
    if(top&&!(x.tk.includes(top)||x.dk.includes(top)))return false;
    if(skip!=="city"&&city&&!(city===NOCITY?!x.city.length:x.city.includes(city)))return false;
    if(ats&&x.ats!==ats)return false;
    if(skip!=="company"&&comp&&x.company!==comp)return false;
    if(q&&!(x.s??=(x.title+" "+x.company+" "+x.loc).toLowerCase()).includes(q))return false;
    return true};
  const nco={},nci={};
  DATA.forEach(x=>{if(pass(x,"company"))nco[x.company]=(nco[x.company]||0)+1;
    if(pass(x,"city"))(x.city.length?x.city:[NOCITY]).forEach(k=>nci[k]=(nci[k]||0)+1)});
  for(const k in coOpt)coOpt[k].textContent=k+" ("+(nco[k]||0)+")";
  for(const k in ciOpt)ciOpt[k].textContent=cityLabel(k)+" ("+(nci[k]||0)+")";
  let rows=DATA.filter(x=>pass(x));
  rows.sort((a,b)=>{let x=a[sortK],y=b[sortK];
    if(sortK==="t"){x=x??-Infinity;y=y??-Infinity;return (x-y)*sortDir}
    return String(x).localeCompare(String(y))*sortDir});
  $("stat").textContent=rows.length+" of "+DATA.length+" jobs"+(und?"":" (dated only)");
  cur=rows;shown=0;$("body").innerHTML="";more();
}
const CHUNK=150;let cur=[],shown=0;
const WL={L:"remote (listed)",D:"remote (description)",M:"mentions remote",H:"hybrid",W:"remote (worldwide)",U:"remote (country not stated)",N:"location not given",I:"India named in the description"};
const rowHtml=x=>`<tr><td>${fmt(x.t,x.fs)}</td>
   <td><a href="${esc(x.url)}" target="_blank" rel="noopener">${esc(x.title)}</a></td><td>${esc(x.company)}</td>
   <td>${esc(x.loc)}</td><td>${x.tk.map(t=>`<span class="tag">title: ${esc(t)}</span>`).join("")}${x.dk.map(t=>`<span class="tag dtag">desc: ${esc(t)}</span>`).join("")}</td><td>${x.w.map(c=>`<span class="tag wtag">${WL[c]}</span>`).join("")}</td><td>${esc(x.ats)}</td></tr>`;
function more(){
  if(shown>=cur.length){$("end").textContent=cur.length?"End of results":"No jobs match these filters";return}
  $("body").insertAdjacentHTML("beforeend",cur.slice(shown,shown+CHUNK).map(rowHtml).join(""));
  shown+=CHUNK;$("end").textContent=Math.min(shown,cur.length)+" of "+cur.length+" shown, scroll for more";
  fillScreen();
}
// The observer only fires when the end marker *enters* view. If it is still in view after more() (e.g. the filter
// changed while scrolled to the bottom), no new event comes, so keep loading until it is out of view.
function fillScreen(){requestAnimationFrame(()=>{if(shown<cur.length&&$("end").getBoundingClientRect().top<innerHeight+600)more()})}
new IntersectionObserver(es=>{if(es[0].isIntersecting)more()},{rootMargin:"600px"}).observe($("end"));
render();
</script></body></html>"""
if cli.keywords is not None:
    title = "India jobs: " + " · ".join(LABEL[k] for k in KEYS)
    h1 = title
else:
    title = "India DevOps / K8s / AI / HPC / MLOps jobs"
    h1 = "India jobs: DevOps · Kubernetes · AI Engineer · HPC · MLOps"
html = (html.replace("__TITLE__", title).replace("__H1__", h1)
        .replace("__KEYWORDS__", ", ".join(LABEL.get(k, k) for k in KEYS))
        .replace("__GENERATED__", dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z"))
        .replace("__DATA__", data).replace("__SNAP__", SNAPSHOT))
report_path = folder / "india_jobs_report.html"
report_path.write_text(html, encoding="utf-8")
print("rows", len(rows), "->", report_path)
if cli.open:
    webbrowser.open(report_path.resolve().as_uri())
