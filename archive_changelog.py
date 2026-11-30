#!/usr/bin/env python3
"""Archive old rows of the Support Engineering Process Changelog into monthly child pages.

Dry run is the default. Needs `pip install requests` and an Atlassian API token:

    export CONFLUENCE_EMAIL=you@circleci.com CONFLUENCE_API_TOKEN=...
    python archive_changelog.py                      # plan only; cutoff = 1st of the month, 3 months back
    python archive_changelog.py --cutoff 2026-09-01  # one-off backfill: archive everything dated before Sep 1
    python archive_changelog.py --apply              # write archives, verify them, then rewrite the main page

Safe order of operations: archive pages are written and verified first; the main page is only
rewritten afterwards, so a failure part-way never loses rows. Existing archive pages are merged
(multiset comparison on date + category + title + summary text), so re-running never duplicates rows.
Rows without a parseable date (the header row) always stay on the main page.

Schedule it monthly (after the daily entry job) with no arguments. On Dec 1, 2026 the default
cutoff is Sep 1, so Sep/Oct/Nov stay and everything older moves.
"""
import argparse
import html
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import date, datetime

PAGE_ID = os.environ.get("CHANGELOG_PAGE_ID", "8709898256")
SPACE_ID = os.environ.get("CHANGELOG_SPACE_ID", "2490369")
BASE = os.environ.get("CONFLUENCE_BASE", "https://circleci.atlassian.net/wiki")
ARCHIVE_PREFIX = "Support Engineering Process Changelog Archive \u2014 "
HEADER = ("<tr><th>Date</th><th>Category</th><th>Entry</th><th>Summary</th>"
          "<th>Source</th><th>Owner</th></tr>")
INDEX = ('<h2>Archive</h2><p>Entries older than three months are moved to monthly archive pages:</p>'
         '<ac:structured-macro ac:name="children"><ac:parameter ac:name="sort">title</ac:parameter>'
         '<ac:parameter ac:name="reverse">true</ac:parameter></ac:structured-macro>')

TABLE_RE = re.compile(r"<table\b[^>]*>.*?</table>", re.S)
ROW_RE = re.compile(r"<tr\b[^>]*>.*?</tr>", re.S)
CELL_RE = re.compile(r"<t[dh]\b[^>]*>(.*?)</t[dh]>", re.S)
TIME_RE = re.compile(r'<time\b[^>]*datetime="(\d{4}-\d{2}-\d{2})"')
TAG_RE = re.compile(r"<[^>]+>")
H2_CHANGELOG_RE = re.compile(r"<h2[^>]*>\s*Changelog\s*</h2>", re.I)


class Conflict(Exception):
    pass


def text(s):
    return " ".join(html.unescape(TAG_RE.sub(" ", s)).split())


def row_date(row):
    m = TIME_RE.search(row)
    if m:
        return date.fromisoformat(m.group(1))
    cells = CELL_RE.findall(row)
    if cells:
        t = text(cells[0])
        for fmt in ("%B %d, %Y", "%b %d, %Y", "%m/%d/%Y", "%Y-%m-%d"):
            try:
                return datetime.strptime(t, fmt).date()
            except ValueError:
                pass
    return None


def row_key(row):
    cells = [text(c) for c in CELL_RE.findall(row)]
    return (row_date(row), tuple(cells[1:4]))


def parse_table(body, strict=True):
    m = TABLE_RE.search(body)
    if not m:
        raise SystemExit("No table found on page")
    table = m.group(0)
    if strict and "<thead" in table:
        raise SystemExit("Unexpected <thead> in table; update the script before running")
    found = list(ROW_RE.finditer(table))
    if not found:
        raise SystemExit("Table has no rows")
    return dict(before=body[:m.start()], open=table[:found[0].start()],
                rows=[f.group(0) for f in found], close=table[found[-1].end():],
                after=body[m.end():])


def default_cutoff(today):
    y, m = today.year, today.month - 3
    if m <= 0:
        y, m = y - 1, m + 12
    return date(y, m, 1)


def plan(body, cutoff):
    t = parse_table(body)
    keep, move = [], defaultdict(list)
    for r in t["rows"]:
        d = row_date(r)
        if d is None or d >= cutoff:
            keep.append(r)
        else:
            move[(d.year, d.month)].append(r)
    return t, keep, move


def new_archive_body(y, m, rows, t):
    main_url = f"{BASE}/pages/viewpage.action?pageId={PAGE_ID}"
    intro = (f"<p><strong>Archive of Support Engineering Process Changelog entries dated "
             f"{date(y, m, 1):%B %Y}.</strong> Rows are moved here verbatim from the "
             f'<a href="{main_url}">main changelog</a> once they are more than three months old. '
             "Do not add new entries on this page.</p>")
    ordered = sorted(rows, key=row_date, reverse=True)  # stable: same-day rows keep original order
    return intro + t["open"] + HEADER + "".join(ordered) + t["close"]


def merge_archive(existing_body, moved):
    """Add missing rows to an existing archive page. Handles <thead>/<tbody> tables (Confluence
    often normalises the header row into <thead> when a page is created through the API/editor)."""
    m = TABLE_RE.search(existing_body)
    if not m:
        raise SystemExit("No table found on archive page")
    table = m.group(0)
    found = list(ROW_RE.finditer(table))
    dated = [f for f in found if row_date(f.group(0))]
    have = [f.group(0) for f in dated]
    need = Counter(map(row_key, moved)) - Counter(map(row_key, have))
    add = []
    for r in moved:
        k = row_key(r)
        if need[k] > 0:
            need[k] -= 1
            add.append(r)
    if not add:
        return existing_body, 0
    merged = sorted(have + add, key=row_date, reverse=True)
    if dated:
        prefix, suffix = table[:dated[0].start()], table[dated[-1].end():]
    else:
        prefix, suffix = table[:found[-1].end()], table[found[-1].end():]
    new_table = prefix + "".join(merged) + suffix
    return existing_body[:m.start()] + new_table + existing_body[m.end():], len(add)


ADF_STATUS_RE = re.compile(r'<ac:adf-node type="status">.*?</ac:adf-node>', re.S)
MACRO_STATUS_RE = re.compile(r'<ac:structured-macro\b[^>]*ac:name="status".*?</ac:structured-macro>', re.S)
STATUS_TITLE_RES = (re.compile(r'key="text">([^<]*)<'), re.compile(r'ac:name="title">([^<]*)<'))
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
TD_RE = re.compile(r"(<td\b[^>]*>)(.*?)(</td>)", re.S)


def status_templates(*html_parts):
    """Category lozenges from the page's own 'Categories' legend, keyed by label (Docs, Tooling, ...)."""
    found = {}
    for part in html_parts:
        for rx in (ADF_STATUS_RE, MACRO_STATUS_RE):
            for m in rx.finditer(part):
                for tr in STATUS_TITLE_RES:
                    tm = tr.search(m.group(0))
                    if tm:
                        found.setdefault(html.unescape(tm.group(1)).strip(), m.group(0))
                        break
    return found


def fresh_ids(markup):
    return UUID_RE.sub(lambda _: __import__("uuid").uuid4().__str__(), markup)


def normalize_categories(rows, templates):
    """Turn plain-text Category cells (2nd column) into the legend's coloured lozenges."""
    out, changed = [], 0
    for r in rows:
        if row_date(r) is None:
            out.append(r)
            continue
        cells = list(TD_RE.finditer(r))
        if len(cells) < 2:
            out.append(r)
            continue
        c = cells[1]
        inner = c.group(2)
        label = text(inner)
        if 'type="status"' in inner or 'ac:name="status"' in inner or label not in templates:
            out.append(r)
            continue
        new_cell = c.group(1) + "<p>" + fresh_ids(templates[label]) + "</p>" + c.group(3)
        out.append(r[:c.start()] + new_cell + r[c.end():])
        changed += 1
    return out, changed


def new_main_body(t, keep):
    before = t["before"]
    if 'ac:name="children"' not in before:
        m = H2_CHANGELOG_RE.search(before)
        before = (before[:m.start()] + INDEX + before[m.start():]) if m else before + INDEX
    return before + t["open"] + "".join(keep) + t["close"] + t["after"]


class Confluence:
    def __init__(self):
        import requests
        self.s = requests.Session()
        self.s.auth = (os.environ["CONFLUENCE_EMAIL"], os.environ["CONFLUENCE_API_TOKEN"])
        self.s.headers["Accept"] = "application/json"

    def _r(self, method, path, **kw):
        r = self.s.request(method, f"{BASE}/api/v2{path}", timeout=60, **kw)
        if r.status_code == 409:
            raise Conflict()
        r.raise_for_status()
        return r.json()

    def get(self, pid):
        return self._r("GET", f"/pages/{pid}", params={"body-format": "storage"})

    def find(self, title):
        res = self._r("GET", "/pages", params={"title": title, "space-id": SPACE_ID,
                                               "body-format": "storage"})["results"]
        return res[0] if res else None

    def create(self, title, body):
        return self._r("POST", "/pages", json={
            "spaceId": SPACE_ID, "status": "current", "title": title, "parentId": PAGE_ID,
            "body": {"representation": "storage", "value": body}})

    def update(self, page, body, msg):
        return self._r("PUT", f"/pages/{page['id']}", json={
            "id": page["id"], "status": "current", "title": page["title"],
            "body": {"representation": "storage", "value": body},
            "version": {"number": page["version"]["number"] + 1, "message": msg}})


def body_of(page):
    return page["body"]["storage"]["value"]


def run(cf, cutoff, apply, rebuild=False, normalize=False):
    main = cf.get(PAGE_ID)
    t, keep, move = plan(body_of(main), cutoff)
    undated = sum(1 for r in t["rows"] if row_date(r) is None)
    moved_total = sum(len(v) for v in move.values())
    print(f"cutoff {cutoff}: {len(t['rows'])} rows ({undated} undated/header) -> "
          f"keep {len(keep)}, move {moved_total}")
    for (y, m), rows in sorted(move.items()):
        existing = cf.find(f"{ARCHIVE_PREFIX}{y}-{m:02d}")
        extra = ""
        if existing:
            _, added = merge_archive(body_of(existing), rows)
            extra = f" (page exists; {added} new rows would be added)"
        print(f"  {y}-{m:02d}: {len(rows)} rows{extra}")
    if undated > 1:
        print(f"  warning: {undated} rows have no parseable date and stay on the main page")
    converted = 0
    if normalize:
        templates = status_templates(t["before"], t["after"])
        print(f"  category lozenges found in the page legend: {sorted(templates) or 'none'}")
        if templates:
            keep, converted = normalize_categories(keep, templates)
        else:
            print("  warning: no lozenges in the legend panel, so categories were not converted")
        print(f"  main page: {converted} plain category cells would become lozenges")
    if not apply:
        print("dry run only; re-run with --apply to write")
        return
    if not moved_total and not converted:
        print("nothing to do")
        return
    if not keep or all(row_date(r) is None for r in keep):
        raise SystemExit("refusing to rewrite: no dated rows would remain on the main page")

    # 1) write archive pages, 2) verify them, 3) only then rewrite the main page
    for (y, m), rows in sorted(move.items()):
        title = f"{ARCHIVE_PREFIX}{y}-{m:02d}"
        existing = cf.find(title)
        if existing and rebuild:
            # main page is still the source of truth for these rows, so rewriting is lossless
            cf.update(existing, new_archive_body(y, m, rows, t), f"Archive: rebuilt with {len(rows)} rows")
        elif existing:
            body, added = merge_archive(body_of(existing), rows)
            if added:
                cf.update(existing, body, f"Archive: added {added} rows")
        else:
            cf.create(title, new_archive_body(y, m, rows, t))
        page = cf.find(title)
        have = Counter(row_key(r) for r in parse_table(body_of(page), strict=False)["rows"] if row_date(r))
        if Counter(map(row_key, rows)) - have:
            raise SystemExit(f"verification failed for {title}; main page left untouched")
        print(f"  verified {title}")

    note = f"Archive: moved {moved_total} rows dated before {cutoff} to monthly pages"
    if converted:
        note += f"; {converted} category cells converted to lozenges"
    cf.update(main, new_main_body(t, keep), note)
    after = parse_table(body_of(cf.get(PAGE_ID)))["rows"]
    if any((row_date(r) or cutoff) < cutoff for r in after):
        raise SystemExit("main page still contains rows older than the cutoff")
    print(f"done: main page now has {len(after)} rows")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cutoff", type=date.fromisoformat, default=None,
                    help="rows dated before this (YYYY-MM-DD) are archived; default 1st of month, 3 months back")
    ap.add_argument("--rebuild-existing", action="store_true",
                    help="overwrite existing archive pages with the exact rows from the main page "
                         "(use once if a hand-made archive page doesn't match)")
    ap.add_argument("--normalize-categories", action="store_true",
                    help="main page only: convert plain-text Category cells to the coloured lozenges "
                         "shown in the page's Categories legend")
    ap.add_argument("--apply", action="store_true", help="write changes (default is a dry run)")
    a = ap.parse_args()
    cutoff = a.cutoff or default_cutoff(date.today())
    cf = Confluence()
    for attempt in range(3):
        try:
            return run(cf, cutoff, a.apply, a.rebuild_existing, a.normalize_categories)
        except Conflict:
            print("page changed while archiving (probably the daily job); retrying", file=sys.stderr)
    raise SystemExit("gave up after 3 conflicts; re-run")


if __name__ == "__main__":
    main()
