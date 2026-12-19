#!/usr/bin/env python3
"""Bring workday.csv up to date with the upstream list (kalil0321/ats-scrapers), keeping our own rows.

  * a site that is in both lists takes the upstream name (they keep correcting the company names);
  * a site only upstream is appended at the end (the order of the rows we have stays, so the split of the
    sites over the runners and their caches stay valid);
  * a site only in our file stays (the sites we added ourselves), unless upstream moved it to another Workday
    host (same tenant and site name on a new wdN): then the upstream row replaces it.

  python3 sync_workday_csv.py            # update workday.csv next to this script in place
  python3 sync_workday_csv.py --dry-run  # only print what would change
"""
from __future__ import annotations

import argparse
import csv
import io
import re
import sys
import urllib.request
from pathlib import Path

UPSTREAM_URL = "https://raw.githubusercontent.com/kalil0321/ats-scrapers/main/ats-companies/workday.csv"
CSV_PATH = Path(__file__).resolve().parent / "workday.csv"
MIN_UPSTREAM_ROWS = 4000   # a download much smaller than this is an error page or a broken file: ignore it
FIELDS = ["name", "slug", "url"]
HOSTED_RE = re.compile(r"https?://([^./]+)\.wd\d+\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Za-z]{2}/)?([^/?#]+)", re.I)


def url_key(url: str) -> str:
    return url.strip().rstrip("/").lower()


def moved_key(url: str) -> str | None:
    """tenant/site of a myworkdayjobs.com address, whatever its wdN host: the same board after a move."""
    m = HOSTED_RE.match(url.strip())
    return f"{m[1]}/{m[2]}".lower() if m else None


def read_rows(text: str) -> list[dict[str, str]]:
    return [{f: (r.get(f) or "") for f in FIELDS} for r in csv.DictReader(io.StringIO(text)) if (r.get("url") or "").strip()]


def merge(local: list[dict[str, str]], upstream: list[dict[str, str]]):
    """Return (merged rows, added, renamed [(old, new)], replaced [(old row, new row)])."""
    up_by_url = {url_key(r["url"]): r for r in upstream}
    local_urls = {url_key(r["url"]) for r in local}
    up_by_board: dict[str, dict[str, str]] = {}
    for r in upstream:
        k = moved_key(r["url"])
        if k:
            up_by_board.setdefault(k, r)
    merged, renamed, replaced = [], [], []
    for r in local:
        u = up_by_url.get(url_key(r["url"]))
        if u:
            if u["name"] and u["name"] != r["name"]:
                renamed.append((r["name"], u["name"]))
            merged.append({**r, "name": u["name"] or r["name"]})
            continue
        board = moved_key(r["url"])
        new = up_by_board.get(board) if board else None
        if new and url_key(new["url"]) != url_key(r["url"]):   # upstream has this board on another host
            replaced.append((r, new))
            continue
        merged.append(r)
    kept = {url_key(r["url"]) for r in merged}
    added = [r for r in upstream if url_key(r["url"]) not in local_urls and url_key(r["url"]) not in kept]
    return merged + added, added, renamed, replaced


def render(rows: list[dict[str, str]]) -> str:
    out = io.StringIO()
    w = csv.DictWriter(out, fieldnames=FIELDS, lineterminator="\n")
    w.writeheader()
    w.writerows(rows)
    return out.getvalue()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--csv", default=str(CSV_PATH), help="the file to update (default: workday.csv next to this script)")
    ap.add_argument("--upstream", default=UPSTREAM_URL, help="URL or path of the upstream list")
    ap.add_argument("--dry-run", action="store_true", help="print the changes, write nothing")
    a = ap.parse_args()

    try:
        if a.upstream.startswith(("http://", "https://")):
            req = urllib.request.Request(a.upstream, headers={"User-Agent": "mncs-jobs-scraper"})
            text = urllib.request.urlopen(req, timeout=60).read().decode("utf-8")
        else:
            text = Path(a.upstream).read_text(encoding="utf-8")
        upstream = read_rows(text)
    except Exception as e:   # the run goes on with the list we have
        print(f"WARNING: could not read the upstream list ({e}); {a.csv} is left as it is", file=sys.stderr)
        return 0
    if len(upstream) < MIN_UPSTREAM_ROWS:
        print(f"WARNING: the upstream list has only {len(upstream)} rows; {a.csv} is left as it is", file=sys.stderr)
        return 0

    path = Path(a.csv)
    local = read_rows(path.read_text(encoding="utf-8"))
    merged, added, renamed, replaced = merge(local, upstream)
    print(f"{len(local)} rows here, {len(upstream)} upstream: {len(added)} added, {len(renamed)} renamed, "
          f"{len(replaced)} moved to another host -> {len(merged)} rows")
    for r in added:
        print(f"  + {r['name']} | {r['url']}")
    for old, new in replaced:
        print(f"  ~ {old['name']} | {old['url']} -> {new['url']}")
    if not a.dry_run:
        path.write_text(render(merged), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
