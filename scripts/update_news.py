#!/usr/bin/env python3
"""Refresh the Tribes In The News data from Pechanga.net.

Reads data/news_stories.json, fetches story pages newer than the highest story ID already
stored (https://pechanga.net/story-p{ID}-1.htm), tags tribes and issues, keeps the last
30 days, and rewrites data/news_stories.json, data/news_mentions.json and data/meta.json.

Usage:
  python3 scripts/update_news.py                 # daily: fetch new stories
  python3 scripts/update_news.py --start 83300   # backfill from a story ID
  python3 scripts/update_news.py --retag         # re-tag stored stories (after editing tribes.py)

Pechanga.net limits requests to roughly 35 pages a minute, so pages are fetched one at a
time with a pause, and the script backs off when the site answers HTTP 429.
"""
import argparse
import datetime as dt
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from tribes import TRIBES, ISSUES, TRIBAL_TERMS  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
STORY_URL = "https://pechanga.net/story-p{id}-1.htm"
UA = "PechangaNetDashboardBot/1.0 (+https://pechanga.net/)"
DELAY = 1.8          # seconds between requests (about 33 a minute)
KEEP_DAYS = 30
MAX_MISSES = 25      # stop after this many consecutive missing IDs

MONTHS = {m: i for i, m in enumerate(["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december"], 1)}


def load(name, default):
    p = os.path.join(DATA, name)
    if not os.path.exists(p):
        return default
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def save(name, obj):
    with open(os.path.join(DATA, name), "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=0, separators=(",", ":"))
        f.write("\n")


def fetch(url):
    """Return (status, text). Retries politely on 429 and transient errors."""
    wait = 30
    for attempt in range(6):
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
                enc = r.headers.get_content_charset() or "utf-8"
                return r.status, raw.decode(enc, errors="replace")
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                retry = e.headers.get("Retry-After")
                time.sleep(int(retry) if retry and retry.isdigit() else wait)
                wait = min(wait * 2, 300)
                continue
            return e.code, ""
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            reason = str(getattr(e, "reason", e))
            if "403" in reason or "Tunnel" in reason or "refused" in reason.lower():
                # The network proxy is refusing pechanga.net: stop now instead of retrying for hours.
                sys.exit("BLOCKED: cannot reach pechanga.net from this environment (%s). "
                         "Allow pechanga.net (or all sites) under Settings > Capabilities in claude.ai." % reason)
            if attempt >= 2:
                return 0, ""
            time.sleep(10)
    return 0, ""


def meta(page, prop):
    m = re.search(r'<meta[^>]+(?:property|name|itemprop)=["\']%s["\'][^>]*content=["\']([^"\']*)["\']' % re.escape(prop), page, re.I)
    if not m:
        m = re.search(r'<meta[^>]+content=["\']([^"\']*)["\'][^>]*(?:property|name|itemprop)=["\']%s["\']' % re.escape(prop), page, re.I)
    return html.unescape(m.group(1)).strip() if m else ""


def strip_tags(s):
    s = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def parse_date(page, text):
    for prop in ("article:published_time", "datePublished", "pubdate", "date", "DC.date.issued"):
        v = meta(page, prop)
        m = re.match(r"(\d{4})-(\d{2})-(\d{2})", v)
        if m:
            return "%s-%s-%s" % m.groups()
    m = re.search(r'<time[^>]+datetime=["\'](\d{4})-(\d{2})-(\d{2})', page)
    if m:
        return "%s-%s-%s" % m.groups()
    m = re.search(r"\b(January|February|March|April|May|June|July|August|September|October|November|December)\s+(\d{1,2}),\s+(20\d\d)\b", text)
    if m:
        return "%04d-%02d-%02d" % (int(m.group(3)), MONTHS[m.group(1).lower()], int(m.group(2)))
    m = re.search(r"\b(\d{1,2})/(\d{1,2})/(20\d\d)\b", text)
    if m:
        return "%04d-%02d-%02d" % (int(m.group(3)), int(m.group(1)), int(m.group(2)))
    return ""


MON3 = {m[:3]: i for m, i in MONTHS.items()}


def field(page, name):
    """Text of a Bulletlink CMS field, e.g. data-cms-field="heading"."""
    m = re.search(r'data-cms-field="%s"[^>]*>(.*?)(?:<div|</span>)' % re.escape(name), page, re.S | re.I)
    return strip_tags(m.group(1)) if m else ""


def story_date(page, today=None):
    """Bulletlink story pages show month and day (e.g. NOV 23); the year comes from the
    article image path (articles-YYYY-MM-DD) when present, else the most recent past year."""
    m = re.search(r'month_DEF">\s*(\w+)\s*</div>\s*<div class="date_DEF">\s*(\d{1,2})', page)
    img = re.search(r"articles-(\d{4})-(\d{2})-(\d{2})", page)
    if m and m.group(1)[:3].lower() in MON3:
        mon, day = MON3[m.group(1)[:3].lower()], int(m.group(2))
        today = today or dt.date.today()
        year = today.year if (mon, day) <= (today.month, today.day) else today.year - 1
        if img and int(img.group(2)) == mon:
            year = int(img.group(1))
        try:
            return dt.date(year, mon, day).isoformat()
        except ValueError:
            pass
    if img:
        return "%s-%s-%s" % img.groups()
    return parse_date(page, strip_tags(page)[:4000])


def parse_story(sid, page):
    title = field(page, "heading") or meta(page, "og:title")
    if not title:
        m = re.search(r"<title>(.*?)</title>", page, re.S | re.I)
        title = strip_tags(m.group(1)) if m else ""
    if not title or re.search(r"page not found|page cannot", title, re.I):
        return None
    desc = meta(page, "og:description") or meta(page, "description")
    body = field(page, "body")
    summary = (desc + " " + body[:500]).strip()
    m = re.search(r'class="menu_DEF[^"]*">([^<]+)<', page)
    category = m.group(1).strip().title() if m else ""
    url = meta(page, "og:url")
    if not url or not url.startswith("http"):
        url = STORY_URL.format(id=sid)
    return {"story_id": sid, "date": story_date(page), "headline": title, "url": url, "category": category, "summary": summary[:700]}


def compile_rules():
    tribes = []
    for name, state, aliases, ctx in TRIBES:
        pats = [re.compile(r"(?<![\w-])" + (a if any(c in a for c in "()?\\[") else re.escape(a)) + r"(?![\w-])") for a in aliases]
        tribes.append((name, state, pats, ctx))
    issues = [(n, [re.compile(p, re.I) for p in ps]) for n, ps in ISSUES]
    tribal = [re.compile(p) for p in TRIBAL_TERMS]
    return tribes, issues, tribal


def tag(story, rules, known_states=None):
    tribes, issues, tribal = rules
    if not story.get("summary") and story.get("tribes") is not None and story.get("issues") is not None:
        # Stored story without its summary text (e.g. seeded from the original dashboard): keep its tags.
        kept = dict(story)
        names = [x for x in story["tribes"].split("; ") if x]
        lookup = {n: s for n, s, _, _ in tribes}
        kept["_states"] = {n: lookup.get(n) or (known_states or {}).get(n, "") for n in names}
        return kept
    text = story["headline"] + ". " + (story.get("summary") or "")
    found = []
    for name, state, pats, ctx in tribes:
        if any(p.search(text) for p in pats) and (not ctx or any(c in text for c in ctx)):
            found.append((name, state))
    # A specific tribe beats a generic match on the same word (e.g. Seminole Nation vs. Seminole Tribe).
    names = [n for n, _ in found]
    if "Seminole Nation of Oklahoma" in names and "Seminole Tribe of Florida" in names and "Florida" not in text:
        found = [f for f in found if f[0] != "Seminole Tribe of Florida"]
    if "Eastern Band of Cherokee Indians" in names and "Cherokee Nation" in names and "Cherokee Nation" not in text:
        found = [f for f in found if f[0] != "Cherokee Nation"]
    is_tribal = bool(found) or any(p.search(text) for p in tribal)
    if not is_tribal:
        return None
    scores = []
    for i, (name, pats) in enumerate(issues):
        hits = sum(len(p.findall(text)) for p in pats)
        if hits:
            scores.append((-hits, i, name))
    scores.sort()
    story = dict(story)
    story["tribes"] = "; ".join(n for n, _ in found)
    story["issues"] = "; ".join(n for _, _, n in scores[:2])
    story["_states"] = {n: s for n, s in found}
    return story


def export_rules():
    """Write the tagging rules as JSON so the same tagging can run in a browser."""
    def alias_src(a):
        return r"(?<![\w-])" + (a if any(c in a for c in "()?\\[") else re.escape(a)) + r"(?![\w-])"
    out = {"tribes": [{"name": n, "state": st, "aliases": [alias_src(a) for a in al], "context": ctx} for n, st, al, ctx in TRIBES],
           "issues": [], "tribal": TRIBAL_TERMS}
    for name, pats in ISSUES:
        items = []
        for p in pats:
            m = re.fullmatch(r"\(\?-i:(.*)\)", p)
            items.append({"src": m.group(1), "flags": "g"} if m else {"src": p, "flags": "gi"})
        out["issues"].append({"name": name, "patterns": items})
    with open(os.path.join(ROOT, "scripts", "rules.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print("wrote scripts/rules.json")


def build_mentions(stories):
    rows = []
    for s in stories:
        states = s.get("_states") or {}
        for t in [x for x in s.get("tribes", "").split("; ") if x]:
            rows.append({"story_id": s["story_id"], "date": s["date"], "kind": "Tribe", "name": t, "state": states.get(t, "")})
        for i in [x for x in s.get("issues", "").split("; ") if x]:
            rows.append({"story_id": s["story_id"], "date": s["date"], "kind": "Issue", "name": i, "state": ""})
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", type=int, help="first story ID to fetch (backfill)")
    ap.add_argument("--max", type=int, default=2000, help="most IDs to try this run")
    ap.add_argument("--retag", action="store_true", help="re-tag stored stories without fetching")
    ap.add_argument("--cache", default=os.path.join(ROOT, ".cache", "stories.json"), help="raw story cache (not published)")
    ap.add_argument("--import", dest="import_file", help="JSON list of stories gathered elsewhere: story_id, date (YYYY-MM-DD), headline, url, and summary (or tribes/issues already tagged); merged instead of fetching")
    ap.add_argument("--export-rules", action="store_true", help="write scripts/rules.json (tribe and issue rules for JavaScript) and exit")
    args = ap.parse_args()
    if args.export_rules:
        export_rules()
        return

    rules = compile_rules()
    state_of = {n: s for n, s, _, _ in TRIBES}
    os.makedirs(os.path.dirname(args.cache), exist_ok=True)
    cache = {}
    if os.path.exists(args.cache):
        with open(args.cache, encoding="utf-8") as f:
            cache = {int(k): v for k, v in json.load(f).items()}

    stories = load("news_stories.json", [])
    known = {s["story_id"] for s in stories}
    raw = {sid: v for sid, v in cache.items()}
    for s in stories:
        raw.setdefault(s["story_id"], {k: s[k] for k in ("story_id", "date", "headline", "url", "tribes", "issues") if k in s} | {"summary": s.get("summary", "")})
    known_states = {m["name"]: m.get("state", "") for m in load("news_mentions.json", []) if m.get("kind") == "Tribe"}

    fetched = 0
    if args.import_file:
        with open(args.import_file, encoding="utf-8") as f:
            for st in json.load(f):
                if st.get("story_id") and st.get("date") and st.get("headline"):
                    raw[int(st["story_id"])] = {k: st[k] for k in ("story_id", "date", "headline", "url", "summary", "tribes", "issues", "category") if k in st}
                    fetched += 1
        args.retag = True
    if not args.retag:
        status, _ = fetch("https://pechanga.net/")
        if status == 0:
            sys.exit("BLOCKED: no response from https://pechanga.net/. Check network access for this environment.")
        print("pechanga.net reachable (HTTP %s)" % status, flush=True)
        sid = args.start or (max(raw) + 1 if raw else None)
        if sid is None:
            sys.exit("No stored stories: pass --start with a recent Pechanga.net story ID.")
        misses = 0
        while misses < MAX_MISSES and fetched < args.max:
            if sid not in raw:
                status, page = fetch(STORY_URL.format(id=sid))
                time.sleep(DELAY)
                st = parse_story(sid, page) if status == 200 and page else None
                if st:
                    raw[sid] = st
                    misses = 0
                    fetched += 1
                    if fetched % 50 == 0:
                        print("fetched", fetched, "through ID", sid, st.get("date"), flush=True)
                        with open(args.cache, "w", encoding="utf-8") as f:
                            json.dump(raw, f, ensure_ascii=False)
                else:
                    misses += 1
            sid += 1
        with open(args.cache, "w", encoding="utf-8") as f:
            json.dump(raw, f, ensure_ascii=False)

    dated = [v for v in raw.values() if v.get("date")]
    if not dated:
        sys.exit("No dated stories found; check the page parser.")
    end = max(dt.date.fromisoformat(v["date"]) for v in dated)
    start = end - dt.timedelta(days=KEEP_DAYS - 1)
    window = [v for v in dated if dt.date.fromisoformat(v["date"]) >= start]
    seen_headlines = set()
    out = []
    for v in sorted(window, key=lambda x: (x["date"], x["story_id"])):
        key = re.sub(r"\W+", " ", v["headline"].lower()).strip()
        if key in seen_headlines:
            continue
        seen_headlines.add(key)
        t = tag(v, rules, known_states)
        if t:
            out.append(t)
    mentions = build_mentions(out)
    for s in out:
        s.pop("_states", None)
        s["summary"] = (s.get("summary") or "")[:240]
    # keep raw cache trimmed to a little more than the window
    cutoff = (start - dt.timedelta(days=7)).isoformat()
    with open(args.cache, "w", encoding="utf-8") as f:
        json.dump({k: v for k, v in raw.items() if not v.get("date") or v["date"] >= cutoff}, f, ensure_ascii=False)

    save("news_stories.json", out)
    save("news_mentions.json", mentions)
    meta_doc = load("meta.json", {})
    meta_doc["news_through"] = end.isoformat()
    meta_doc["news_from"] = start.isoformat()
    meta_doc["updated"] = max(meta_doc.get("updated") or "", end.isoformat())
    save("meta.json", meta_doc)
    total_raw = len(window)
    print(json.dumps({"fetched_new": fetched, "stories_in_window": total_raw, "tribal_stories": len(out),
                      "tribes_named": len({m['name'] for m in mentions if m['kind'] == 'Tribe'}),
                      "from": start.isoformat(), "through": end.isoformat(), "unknown_state_tribes": sorted({m['name'] for m in mentions if m['kind'] == 'Tribe' and m['name'] not in state_of})}))


if __name__ == "__main__":
    main()
