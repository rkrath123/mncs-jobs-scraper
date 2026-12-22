#!/usr/bin/env python3
"""Recall audit: does the scraper miss India jobs that a company lists?

It reads every job a company lists (no keyword search, no location filter), applies a much wider notion of
"looks like India" than the scraper uses, and reports the jobs the scraper's own location test rejects.

  python3 tools/audit_india.py locations [--kinds greenhouse,lever,ashby] [--out audit_locations.json]
  python3 tools/audit_india.py inventory [--names-file names.json] [--shard I/N] [--out audit_inventory.json]
      ("inventory": for every company, how many India jobs its configured source lists at all, how many are
       recent, how many match the keywords: tells "no India jobs" from "no matching job in the last 14 days")
  python3 tools/audit_india.py hidden [--names-file names.json] [--shard I/N] [--out audit_hidden.json]
      ("hidden": Workday sites without a country filter: India jobs whose location the engine's text test rejects,
       found by reading the job page of every distinct location text and of every "N Locations" job)
  python3 tools/audit_india.py recall --kinds workday,oracle,smartrecruiters [--shard I/N] [--out audit_recall.json]
      ("recall": list ALL of a company's India jobs, match the keywords on the client side, and report the matches
       the scraper's own fetcher did not return)

Each platform has one small lister in LISTERS (company config -> [{"title", "location", "text", "country"}]).
Adding a platform means adding one function there; nothing else in the engine is touched.
"""
import argparse
import concurrent.futures as cf
import glob
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tools")]
import jobs_engine as E  # noqa: E402

# Wider than the engine's INDIA_CITIES: states and the cities the engine does not know.
WIDE_INDIA = re.compile(
    r"(?<![a-z])(india|bharat|karnataka|maharashtra|telangana|tamil ?nadu|kerala|gujarat|haryana|uttar pradesh|"
    r"rajasthan|west bengal|andhra pradesh|odisha|madhya pradesh|uttarakhand|jharkhand|chhattisgarh|bihar|assam|"
    r"mysuru|mysore|mangaluru|mangalore|hubli|belgaum|belagavi|thane|navi mumbai|nashik|nagpur|aurangabad|kolhapur|"
    r"surat|rajkot|gandhinagar|lucknow|kanpur|varanasi|agra|ghaziabad|faridabad|greater noida|noida|gurgaon|gurugram|"
    r"panchkula|ludhiana|amritsar|jalandhar|dehradun|bhopal|patna|ranchi|jamshedpur|raipur|bhilai|guwahati|"
    r"visakhapatnam|vizag|vijayawada|tirupati|madurai|trichy|tiruchirappalli|salem tamil|kozhikode|calicut|thrissur|"
    r"thiruvananthapuram|trivandrum|kochi|cochin|panaji|goa|pondicherry|puducherry|mohali|chandigarh|jaipur|indore|"
    r"vadodara|bhubaneswar|coimbatore|ahmedabad|kolkata|calcutta|hyderabad|secunderabad|chennai|bengaluru|bangalore|"
    r"bangaluru|banglore|mumbai|bombay|pune|delhi|ncr)(?![a-z])", re.I)


def make_args():
    import discover_sites as DS
    a = DS.ARGS
    a.skills = []
    a.max_age_days = 3650
    return a


# --------------------------------------------------------------------------- listers: every job, any location
def list_greenhouse(c):
    for j in E.http_json(f"https://boards-api.greenhouse.io/v1/boards/{c['board']}/jobs?content=true").get("jobs", []):
        yield {"title": j["title"], "location": (j.get("location") or {}).get("name", ""),
               "text": E.strip_tags(E.htmllib.unescape(j.get("content") or "")), "country": "",
               "age": E.age_from_iso(j.get("first_published") or j.get("updated_at") or "")}


def list_lever(c):
    for p in E.http_json(f"https://api.lever.co/v0/postings/{c['company_id']}?mode=json"):
        cat = p.get("categories") or {}
        yield {"title": p["text"], "location": "; ".join(cat.get("allLocations") or [cat.get("location") or ""]),
               "text": p.get("descriptionPlain", ""), "country": "",
               "age": (E.date.today() - E.date.fromtimestamp(p["createdAt"] / 1000)).days if p.get("createdAt") else None}


def list_ashby(c):
    for p in E.http_json(f"https://api.ashbyhq.com/posting-api/job-board/{c['board']}").get("jobs", []):
        if p.get("isListed") is False:
            continue
        places = [p.get("location") or ""] + [(x.get("location") if isinstance(x, dict) else x) or ""
                                              for x in p.get("secondaryLocations") or []]
        yield {"title": p["title"], "location": "; ".join(x for x in places if x),
               "text": p.get("descriptionPlain") or "",
               "country": ((p.get("address") or {}).get("postalAddress") or {}).get("addressCountry") or "",
               "age": E.age_from_iso(p.get("publishedAt") or "")}


LISTERS = {"greenhouse": list_greenhouse, "lever": list_lever, "ashby": list_ashby}


# --------------------------------------------------------------------------- listers: every India job
# For platforms whose search is server side (keyword) the scraper's recall can only be judged against a listing
# made without keywords. Each function yields {"url", "title", "location", "text", "posted_age"} for India jobs.
def india_workday(c, a, full_text_up_to=None):
    api, web, hdr, facet, applied, count, total, _exact = E.workday_scope(c, a)
    if not facet:
        raise RuntimeError("no India filter on this site")
    rows, off = [], 0
    while off < min(count or 0, 1500):
        r = E.http_json(api, {"appliedFacets": applied, "limit": 20, "offset": off, "searchText": ""}, hdr)
        page = [p for p in r.get("jobPostings", []) if "title" in p and "externalPath" in p]
        if not page:
            break
        rows += page
        off += 20
    limit = FULL_TEXT_UP_TO if full_text_up_to is None else full_text_up_to
    for p in rows:
        text = ""
        if len(rows) <= limit:   # small site: the description decides too (the site search reads it)
            try:
                d = E.http_json(f"https://{c['host']}/wday/cxs/{c['tenant']}/{c['site']}" + p["externalPath"],
                                headers={"Origin": f"https://{c['host']}"})["jobPostingInfo"]
                text = E.strip_tags(d.get("jobDescription", ""))
            except Exception:
                pass
        yield {"url": web + p["externalPath"], "title": p["title"], "location": p.get("locationsText", ""),
               "text": text, "age": E.age_from_text(p.get("postedOn", ""))}


def india_oracle(c, a):
    """Every India job of an Oracle HCM site: read the whole site (no keyword: a keyword search does not match the
    location), newest first, and keep the jobs of the country."""
    offset = 0
    while True:
        finder = f'findReqs;siteNumber={c["site"]},limit=25,offset={offset},sortBy=POSTING_DATES_DESC'
        url = (f"https://{c['host']}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
               f"?onlyData=true&expand=requisitionList.secondaryLocations&finder={E.urllib.parse.quote(finder)}")
        item = (E.http_json(url).get("items") or [{}])[0]
        reqs = item.get("requisitionList", [])
        for r in reqs:
            places = [r.get("PrimaryLocation", "")] + [s.get("Name", "") for s in r.get("secondaryLocations", [])]
            if r.get("PrimaryLocationCountry") == a.country_code or any(a.country.lower() in x.lower() for x in places):
                yield {"url": f"https://{c['host']}/hcmUI/CandidateExperience/en/sites/{c['site']}/job/{r['Id']}",
                       "title": r["Title"], "location": "; ".join(x for x in places if x),
                       "text": r.get("ShortDescriptionStr") or "", "age": E.age_from_iso(r.get("PostedDate", ""))}
        offset += 25
        if not reqs or offset >= item.get("TotalJobsCount", 0):
            break


def india_smartrecruiters(c, a):
    offset = 0
    while True:
        q = E.urllib.parse.urlencode({"country": a.country_code.lower(), "limit": 100, "offset": offset})
        r = E.http_json(f"https://api.smartrecruiters.com/v1/companies/{c['company_id']}/postings?{q}")
        rows = r.get("content", [])
        for p in rows:
            loc = p.get("location") or {}
            if (loc.get("country") or "").lower() == a.country_code.lower():
                yield {"url": f"https://jobs.smartrecruiters.com/{c['company_id']}/{p['id']}", "title": p["name"],
                       "location": loc.get("fullLocation", ""), "text": "", "age": E.age_from_iso(p.get("releasedDate", ""))}
        offset += 100
        if len(rows) < 100 or offset >= r.get("totalFound", 0):
            break


_kw_hits = E.kw_hits


def _kw_hits_blank(text, a):
    """The engine's client-side keyword filter (D. E. Shaw, Apple, Meta, Lever, ...) matches every job when the
    keyword list is the single blank term the inventory searches with."""
    return [""] if list(a.keywords) == [""] else _kw_hits(text, a)


E.kw_hits = _kw_hits_blank


def india_by_blank_search(c, a):
    """Platforms whose fetcher passes the keyword to the site's search (Eightfold, Phenom, Jibe): the same fetcher
    with an empty keyword lists every India job, through the same location test."""
    import copy
    b = copy.copy(a)
    b.keywords, b.max_per_term = [""], 3000
    for j in E.FETCHERS[c["kind"]](c, b):
        yield {"url": j["url"], "title": j["title"], "location": j["location"], "text": j["text"], "age": j["age_days"]}


FULL_TEXT_UP_TO = 80   # Workday sites with more India jobs are matched on titles only (--full-text-up-to)
INDIA_LISTERS = {"workday": india_workday, "oracle": india_oracle, "smartrecruiters": india_smartrecruiters,
                 **dict.fromkeys(["eightfold", "phenom", "jibe", "avature", "avature_folder", "radancy", "icims", "taleo",
                                 "cornerstone", "brassring", "coveo", "connectid", "amazon", "google", "meta", "ibm",
                                 "sap", "apple", "goldman", "deshaw", "bofa", "atlassian"], india_by_blank_search)}


# --------------------------------------------------------------------------- the audit
def load_companies(kinds):
    out = []
    for f in sorted(glob.glob(str(ROOT / "sectors" / "*" / "companies.json"))):
        for kind, rows in json.load(open(f)).items():
            if kind in kinds and isinstance(rows, list):
                out += [{**c, "kind": kind} for c in rows]
    return out


def india_jobs_of(c, a):
    """Every India job the company's configured source lists: [{"title", "location", "text", "age"}]."""
    kind = c["kind"]
    if kind in LISTERS:   # a whole-board listing: keep what looks like India
        return [j for j in LISTERS[kind](c)
                if E.loc_ok(j["location"], a) or WIDE_INDIA.search(j["location"])
                or (j["country"] or "").lower() == a.country.lower()]
    lister = INDIA_LISTERS.get(kind) or india_by_blank_search
    if kind == "workday" and not E.workday_scope(c, a)[-1]:   # no country value: the fetcher also reads the whole site
        lister = india_by_blank_search
    return list(lister(c, a))


def audit_inventory(c, a, window=14):
    """Counts of a company's India jobs: all, recent (age unknown counts as recent) and matching the keywords."""
    jobs = india_jobs_of(c, a)
    recent = [j for j in jobs if j.get("age") is None or j["age"] <= window]
    hits = [j for j in recent if E.kw_hits(j["title"] + " " + j["text"], a)]
    ages = [j["age"] for j in jobs if j.get("age") is not None]
    status = ("keyword_jobs_in_window" if hits else "india_jobs_none_match_keywords" if recent
              else "india_jobs_all_older_than_window" if jobs else "no_india_jobs_listed")
    return {"status": status, "india_jobs": len(jobs), "recent": len(recent), "keyword_jobs": len(hits),
            "newest_age": min(ages) if ages else None, "sample": [j["title"] for j in jobs[:4]]}


RANK = ["keyword_jobs_in_window", "india_jobs_none_match_keywords", "india_jobs_all_older_than_window",
        "no_india_jobs_listed"]


def merge_inventory(x, y):
    """A company with several sites (Intertek: CX_1 and CX_2001): the sum of their counts, the best status."""
    if "error" in x or "error" in y:   # an unread site means the total is a lower bound: keep what was read
        ok = y if "error" in x else x
        return {**ok, "partial_error": (x if "error" in x else y)["error"]} if "error" not in ok else x
    ages = [v for v in (x["newest_age"], y["newest_age"]) if v is not None]
    return {"status": min(x["status"], y["status"], key=RANK.index),
            "india_jobs": x["india_jobs"] + y["india_jobs"], "recent": x["recent"] + y["recent"],
            "keyword_jobs": x["keyword_jobs"] + y["keyword_jobs"], "newest_age": min(ages) if ages else None,
            "sample": (x["sample"] + y["sample"])[:4]}


def audit_hidden(c, a, window=14):
    """Workday sites searched by text (no country value): India jobs the engine's location test rejects."""
    api, web, hdr, facet, _applied, _count, _total, exact = E.workday_scope(c, a)
    if exact:
        return {"skipped": "country filter"}
    hints, rows, off, total = c.get("location_hints", []), [], 0, None
    while off < 3000:
        r = E.http_json(api, {"appliedFacets": {}, "limit": 20, "offset": off, "searchText": ""}, hdr)
        page = [p for p in r.get("jobPostings", []) if "title" in p and "externalPath" in p]
        total = r.get("total", 0) if total is None else total   # only the first page reports it
        if not page:
            break
        rows += page
        off += 20
        if off >= total:
            break
    by_loc = {}
    for p in rows:
        loc = p.get("locationsText", "")
        if not E.loc_ok(loc + " " + p["externalPath"], a, hints):
            by_loc.setdefault(loc, []).append(p)
    hidden, checked = [], 0
    for loc, posts in by_loc.items():
        many = re.fullmatch(r"\d+ Locations", loc)
        for p in (posts if many else posts[:1]):   # one page tells what a location text means; "N Locations" varies
            try:
                d = E.http_json(f"https://{c['host']}/wday/cxs/{c['tenant']}/{c['site']}" + p["externalPath"],
                                headers={"Origin": f"https://{c['host']}"})["jobPostingInfo"]
            except Exception:
                continue
            checked += 1
            places = " ".join([d.get("location") or ""] + list(d.get("additionalLocations") or []))
            if "india" in ((d.get("country") or {}).get("descriptor") or "").lower() or WIDE_INDIA.search(places):
                text = E.strip_tags(d.get("jobDescription", ""))
                for q in (posts if not many else [p]):
                    hidden.append({"title": q["title"], "location": loc, "places": places[:80], "url": web + q["externalPath"],
                                   "age": E.age_from_text(q.get("postedOn", "")),
                                   "kw": E.kw_hits(q["title"] + " " + (text if q is p else ""), a)})
    return {"jobs": len(rows), "rejected_locations": len(by_loc), "pages_read": checked, "hidden": hidden,
            "hidden_recent_keyword": [h for h in hidden if h["kw"] and (h["age"] is None or h["age"] <= window)]}


def audit_locations(c, a):
    """Jobs whose location the engine rejects although it names an Indian place: [(location, title, keywords)]."""
    missed, seen = [], set()
    for j in LISTERS[c["kind"]](c):
        loc = j["location"]
        engine_ok = E.loc_ok(loc, a) or (j["country"] and j["country"].lower() == a.country.lower())
        if engine_ok or not WIDE_INDIA.search(loc):
            continue
        key = (loc, j["title"])
        if key not in seen:
            seen.add(key)
            missed.append({"location": loc, "title": j["title"], "keywords": E.kw_hits(j["title"] + " " + j["text"], a)})
    return missed


def workflow_keywords():
    """The keyword list scrape_all_sector searches by default."""
    m = re.search(r'default: "([^"]+)"', (ROOT / ".github" / "workflows" / "scrape.yml").read_text())
    return [k.strip() for k in m.group(1).split(",") if k.strip()]


def audit_recall(c, a):
    """Keyword matches among the company's India jobs that the scraper's fetcher did not return."""
    listed = list(INDIA_LISTERS[c["kind"]](c, a))
    got = {j["url"] for j in E.FETCHERS[c["kind"]](c, a)}
    hits = [{**j, "kw": E.kw_hits(j["title"] + " " + j["text"], a)} for j in listed]
    hits = [j for j in hits if j["kw"]]
    return {"india_jobs": len(listed), "keyword_jobs": len(hits), "scraper_jobs": len(got),
            "missed": [j for j in hits if j["url"] not in got]}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("what", choices=["locations", "recall", "inventory", "hidden"])
    ap.add_argument("--kinds", default=None)
    ap.add_argument("--shard", default="", help="I/N: every N-th company, starting at I")
    ap.add_argument("--full-text-up-to", type=int, default=80,
                    help="Workday: read every description when the site has at most this many India jobs")
    ap.add_argument("--names-file", default="", help="only the companies named in this JSON list")
    ap.add_argument("--out", default="")
    ap.add_argument("--workers", type=int, default=6)
    args = ap.parse_args()
    a = make_args()
    recall = args.what == "recall"
    inventory = args.what == "inventory"
    hidden = args.what == "hidden"
    kinds = (args.kinds or ",".join(INDIA_LISTERS if recall else E.FETCHERS if inventory else
                                    ["workday"] if hidden else LISTERS)).split(",")
    companies = load_companies(set(kinds))
    if args.names_file:
        wanted = set(json.loads(Path(args.names_file).read_text()))
        companies = [c for c in companies if c["name"] in wanted]
    if args.shard:
        i, n = (int(x) for x in args.shard.split("/"))
        companies = [c for k, c in enumerate(companies) if k % n == i]
    global FULL_TEXT_UP_TO
    FULL_TEXT_UP_TO = args.full_text_up_to
    args.out = args.out or f"audit_{args.what}.json"
    if recall or inventory or hidden:
        a.keywords = workflow_keywords()

    def one(c):
        try:
            return c["name"], (audit_inventory if inventory else audit_hidden if hidden else audit_recall if recall else audit_locations)(c, a)
        except Exception as e:
            return c["name"], {"error": str(e)[:100]}
    result = {}
    with cf.ThreadPoolExecutor(args.workers) as ex:
        for name, r in ex.map(one, companies):
            result[name] = merge_inventory(result[name], r) if inventory and name in result else r
    Path(args.out).write_text(json.dumps(result, indent=1, ensure_ascii=False))
    errors = sum(isinstance(r, dict) and "error" in r for r in result.values())
    if hidden:
        bad = {n: r for n, r in result.items() if r.get("hidden")}
        print(f"{len(companies)} sites: {len(bad)} with India jobs the engine rejects "
              f"({sum(len(r['hidden']) for r in bad.values())} jobs, "
              f"{sum(len(r['hidden_recent_keyword']) for r in bad.values())} recent keyword jobs), {errors} errors")
    elif inventory:
        counts = {}
        for r in result.values():
            key = r.get("status", "error")
            counts[key] = counts.get(key, 0) + 1
        print(f"{len(companies)} companies: {counts}")
    elif recall:
        bad = {n: r for n, r in result.items() if "missed" in r and r["missed"]}
        print(f"{len(companies)} companies audited, {len(bad)} with keyword jobs the scraper missed "
              f"({sum(len(r['missed']) for r in bad.values())} jobs), {errors} errors")
    else:
        bad = {n: r for n, r in result.items() if isinstance(r, list) and r}
        print(f"{len(companies)} companies audited, {len(bad)} with Indian-looking jobs the engine rejects, {errors} errors")


if __name__ == "__main__":
    main()
