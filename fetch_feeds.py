#!/usr/bin/env python3
"""Fare Radar curated deal feeds.

Reads public RSS/Atom feeds from deal sites run by people (error fares, sales,
premium cabins), keeps only posts about Vancouver or Manila, and writes:

  feeds.json               posts (headline + link only) and the status of each feed
  data/new_curated.json    posts not seen on earlier runs (for the email)
  data/seen_curated.json   ids of posts already seen

Only titles and links are stored. Each post links back to its own site.
A feed that fails is recorded in feeds.json and skipped; it never stops the run.
"""
import datetime as dt
import email.utils
import hashlib
import html
import json
import os
import re
import ssl
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "data")
OUT = os.path.join(ROOT, "feeds.json")

# Secret Flying and Reddit were tried and both refuse automated visits from GitHub's servers,
# so they are left out. Add a feed here and the Deal sites tab shows whether it loaded.
# "all": True means every post on the site is a flight deal from a home airport, so posts are
# kept without needing Vancouver or Manila in the headline.
# "alt" lists more feed paths to try when the first one does not parse, and feeds.json
# records which one worked. Tried and dropped, all tested from GitHub's servers:
#   Secret Flying, Reddit r/flightdeals, The Poor Traveler  refuse automated visits (403 / 429)
#   YVR Deals            404 on /feed, /feed/, /rss and /?feed=rss2, so it appears to have no RSS
#   Airfarewatchdog      404 on /rss, /blog/rss and /feed, and /blog/feed/ returns a web page
#   Philippine Flight Network   TLS handshake fails, with and without www
FEEDS = [
    {"name": "Flytrippers", "url": "https://flytrippers.com/feed/"},
    {"name": "The Flight Deal", "url": "https://www.theflightdeal.com/feed/"},
    {"name": "Fly4Free", "url": "https://www.fly4free.com/feed/"},
    {"name": "Out of Town Blog", "url": "https://outoftownblog.com/feed/"},
]
UA = "Mozilla/5.0 (compatible; fare-radar/1.0; personal flight deal tracker)"
KEEP_DAYS = 14
MAX_ITEMS = 150

HOME = re.compile(r"\b(vancouver|vancouverites?|yvr|manila|mnl)\b", re.I)
# the home city named as a destination, so "Warsaw to the Philippines" can be thrown out
LANDS_HOME = re.compile(r"\b(vancouver|yvr|manila|mnl|philippines?)\b", re.I)
# deal sites write a route as "Vancouver to Tokyo", "Seattle - Manila" or "Seattle – Manila"
ROUTE_SPLIT = re.compile(r"\s+(?:to|-|>)\s+|\s*[–—→]\s*", re.I)
# "from Vancouver", so a headline that puts the home city after "to" can still be kept
FROM_HOME = re.compile(r"\bfrom\s+[^.,;]{0,30}?\b(vancouver|yvr|manila|mnl)\b", re.I)
FLIGHT = re.compile(r"(fares?|flights?|flying|airlines?|airfare|round.?trip|one.?way|"
                    r"non.?stop|seat sale|piso|promo|business class|[$€£]\s?\d)", re.I)
NOT_FLIGHT = re.compile(r"\b(hotels?|resorts?|hostels?|airbnb|cruises?|car rental)\b", re.I)
ERROR = re.compile(r"error fare|mistake fare|pricing error|glitch|price error", re.I)
TAGS = re.compile(r"<[^>]+>")


def leaves_home(title, tags):
    """True when the post looks like a flight LEAVING Vancouver or Manila.

    Without this, feeds that cover a whole country fill the page with fares into
    Manila from Europe, which are no use when you are flying out of Manila.
    """
    if not HOME.search(title + " " + " ".join(tags)):
        return False
    parts = ROUTE_SPLIT.split(title)
    if len(parts) > 1 and any(LANDS_HOME.search(p) for p in parts[1:]):
        # the home city sits on the arriving side of the route
        return bool(HOME.search(parts[0]) or FROM_HOME.search(title))
    return True


def worth_keeping(title, tags, every=False):
    """A post is kept if it is about a flight and the flight leaves a home airport."""
    if NOT_FLIGHT.search(title) or not FLIGHT.search(title):
        return False
    return True if every else leaves_home(title, tags)


def ctx():
    for var in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        path = os.environ.get(var)
        if path and os.path.exists(path):
            return ssl.create_default_context(cafile=path)
    return ssl.create_default_context()


CTX = ctx()


def load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def clean(text):
    return " ".join(html.unescape(TAGS.sub(" ", text or "")).split())


def parse_date(text):
    text = (text or "").strip()
    if not text:
        return None
    try:
        d = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError):
        d = None
    if d is None:
        try:
            d = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.astimezone(dt.timezone.utc)


def local(tag):
    return tag.rsplit("}", 1)[-1]


def parse_feed(raw):
    """Return [{title, link, date, tags}] from RSS 2.0 or Atom bytes."""
    root = ET.fromstring(raw)
    items = []
    for el in root.iter():
        name = local(el.tag)
        if name not in ("item", "entry"):
            continue
        row = {"title": "", "link": "", "date": "", "tags": []}
        for ch in el:
            n = local(ch.tag)
            if n == "title":
                row["title"] = clean("".join(ch.itertext()))
            elif n == "link":
                row["link"] = (ch.get("href") or (ch.text or "")).strip() or row["link"]
            elif n in ("pubDate", "published", "updated", "date") and not row["date"]:
                row["date"] = (ch.text or "").strip()
            elif n == "category":
                tag = clean(ch.get("term") or ch.text or "")
                if tag:
                    row["tags"].append(tag)
        if row["title"] and row["link"].startswith("http"):
            items.append(row)
    return items


def fetch(url, tries=2, timeout=45):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*"})
            with urllib.request.urlopen(req, context=CTX, timeout=timeout) as r:
                return r.read()
        except Exception as e:
            last = e
            if i + 1 < tries:
                time.sleep(2)
    raise RuntimeError(str(last))


def load_feed(feed, fetcher):
    """Try the feed's URL, then any in "alt", until one parses. Returns (url, posts).

    Candidates get one quick attempt each so a site with no feed cannot stall the run;
    a feed with only one URL keeps the normal retry.
    """
    cands = [feed["url"]] + list(feed.get("alt", []))
    solo = len(cands) == 1
    last = None
    for u in cands:
        try:
            return u, parse_feed(fetcher(u, 2 if solo else 1, 45 if solo else 20))
        except Exception as e:
            last = e
    raise last


def run(feeds=FEEDS, fetcher=fetch, now=None):
    now = now or dt.datetime.now(dt.timezone.utc)
    prev = load(OUT, {})
    old = {i["id"]: i for i in prev.get("items", [])}
    status, found = [], {}
    for feed in feeds:
        st = {"name": feed["name"], "url": feed["url"], "ok": False, "posts": 0, "matched": 0, "error": "",
              "checked_at": now.isoformat(timespec="seconds")}
        try:
            st["url"], posts = load_feed(feed, fetcher)
            st["ok"], st["posts"] = True, len(posts)
            skipped = []
            for p in posts:
                if not worth_keeping(p["title"], p["tags"], feed.get("all", False)):
                    # log posts that name a home city but were thrown out, so an over-strict
                    # rule shows up in the run log instead of quietly emptying the tab
                    if HOME.search(p["title"] + " " + " ".join(p["tags"])):
                        skipped.append(p["title"][:90])
                    continue
                d = parse_date(p["date"]) or now
                iid = hashlib.sha1(p["link"].encode()).hexdigest()[:16]
                found[iid] = {"id": iid, "source": feed["name"], "title": p["title"][:220], "link": p["link"],
                              "published": d.isoformat(timespec="seconds"), "error": bool(ERROR.search(p["title"]))}
                if feed.get("all"):
                    found[iid]["all"] = True
                st["matched"] += 1
        except Exception as e:
            st["error"] = str(e)[:160]
            print(f"  {feed['name']}: FAILED ({st['error']})")
        else:
            print(f"  {feed['name']}: {st['posts']} posts, {st['matched']} about Vancouver or Manila")
            for t in skipped[:5]:
                print(f"      skipped (not a flight out of home): {t}")
        status.append(st)

    # keep recent posts from earlier runs, so a post does not vanish when the site drops it from its feed.
    # They are re-checked against the current rules, on the headline alone, so tightening the rules
    # clears out posts that an older run let through.
    cutoff = (now - dt.timedelta(days=KEEP_DAYS)).isoformat(timespec="seconds")
    kept_old = {k: v for k, v in old.items()
                if v["published"] >= cutoff and worth_keeping(v["title"], [], v.get("all", False))}
    items = {**kept_old, **found}
    items = sorted(items.values(), key=lambda i: i["published"], reverse=True)[:MAX_ITEMS]

    seen_path = os.path.join(DATA, "seen_curated.json")
    first_run = not os.path.exists(seen_path)
    seen = set(load(seen_path, []))
    new = [i for i in items if i["id"] not in seen]
    seen |= {i["id"] for i in items}

    save(OUT, {"generated_at": now.isoformat(timespec="seconds"), "feeds": status, "items": items})
    save(seen_path, sorted(seen)[-1000:])
    save(os.path.join(DATA, "new_curated.json"),
         {"generated_at": now.isoformat(timespec="seconds"), "first_run": first_run, "items": new})
    print(f"{len(items)} posts kept, {len(new)} new")
    return 0


if __name__ == "__main__":
    sys.exit(run())
