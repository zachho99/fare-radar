#!/usr/bin/env python3
"""Double-check new deals on Google Flights (through SerpApi) before they are emailed.

For each deal that is about to be emailed, this asks Google Flights for the same route and
dates and records whether the price is still there. The result is added to deals.json and
data/new_deals.json, so the page and the email can show it.

Free SerpApi plan: 250 searches a month, so this is rationed:
  - at most MAX_PER_RUN checks per run, best deals first
  - at most MONTH_CAP checks per calendar month
  - a result is reused for CACHE_DAYS days
  - nothing is checked on the very first run
  - the first run that has a key checks one deal, to prove the setup works

Needs the SERPAPI_KEY environment variable (a GitHub repository secret).
Run with --route YVR-TYO to check one route right now.
"""
import datetime as dt
import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from notify import worth_sending

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "data")
SERP = "https://serpapi.com/search.json"
AIRPORTS_URL = "https://api.travelpayouts.com/data/en/airports.json"

MAX_PER_RUN = 3
MONTH_CAP = 240
CACHE_DAYS = 3
TOLERANCE = 1.10   # Google within 10% of the fare we found counts as confirmed


def ssl_context():
    for var in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        path = os.environ.get(var)
        if path and os.path.exists(path):
            return ssl.create_default_context(cafile=path)
    return ssl.create_default_context()


CTX = ssl_context()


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


def get_json(url, tries=2):
    err = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "fare-radar/1.0"})
            with urllib.request.urlopen(req, context=CTX, timeout=60) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:200]
            raise RuntimeError(f"HTTP {e.code}: {body}")
        except Exception as e:
            err = e
            time.sleep(2 ** i)
    raise RuntimeError(str(err))


def airport_map():
    """City code (TYO) -> airport codes (HND, NRT). Cached for 30 days."""
    cache = os.path.join(DATA, "airports.json")
    if os.path.exists(cache) and time.time() - os.path.getmtime(cache) < 30 * 86400:
        return load(cache, {})
    out = {}
    for a in get_json(AIRPORTS_URL):
        if a.get("flightable") and a.get("iata_type") == "airport":
            out.setdefault(a["city_code"], []).append(a["code"])
    save(cache, out)
    return out


def check(route, key, airports):
    """Ask Google Flights about one route and dates. Returns a result dict."""
    dest = route["dest"]
    arrival = ",".join(airports.get(dest, [dest]))
    q = urllib.parse.urlencode({
        "engine": "google_flights", "departure_id": route["origin"], "arrival_id": arrival,
        "outbound_date": route["depart"], "return_date": route["ret"], "type": 1,
        "currency": "USD", "hl": "en", "adults": 1, "api_key": key})
    d = get_json(f"{SERP}?{q}")
    return interpret(route, d)


def interpret(route, d):
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    res = {"origin": route["origin"], "dest": route["dest"], "depart": route["depart"], "ret": route["ret"],
           "our_price": route["price"], "checked_at": now, "google_price": None, "level": None,
           "typical": None, "status": "none"}
    if d.get("error") and not (d.get("best_flights") or d.get("other_flights")):
        msg = str(d["error"])
        if "hasn't returned any results" in msg or "no results" in msg.lower():
            return res
        raise RuntimeError(msg[:200])
    prices = [f["price"] for f in (d.get("best_flights") or []) + (d.get("other_flights") or []) if f.get("price")]
    ins = d.get("price_insights") or {}
    res["level"] = ins.get("price_level")
    rng = ins.get("typical_price_range")
    res["typical"] = rng if isinstance(rng, list) and len(rng) == 2 else None
    if prices:
        res["google_price"] = min(prices)
        res["status"] = "confirmed" if res["google_price"] <= route["price"] * TOLERANCE else "higher"
    return res


def apply(results, *files):
    """Attach verification results to matching routes in deals.json / new_deals.json."""
    for path, key in files:
        doc = load(path, None)
        if not doc:
            continue
        changed = False
        for r in doc.get(key, []):
            v = results.get((r["origin"], r["dest"], r.get("depart"), r.get("ret")))
            if v:
                r["verify"] = {k: v[k] for k in ("status", "google_price", "level", "typical", "checked_at")}
                changed = True
        if changed:
            save(path, doc)


def main():
    now = dt.datetime.now(dt.timezone.utc)
    month = now.strftime("%Y-%m")
    cache_path = os.path.join(DATA, "verified.json")
    usage_path = os.path.join(DATA, "serpapi_usage.json")
    status_path = os.path.join(DATA, "serpapi_status.json")

    cache = load(cache_path, {})
    cutoff = (now - dt.timedelta(days=CACHE_DAYS)).isoformat(timespec="seconds")
    cache = {k: v for k, v in cache.items() if v["checked_at"] >= cutoff}
    results = {(v["origin"], v["dest"], v["depart"], v["ret"]): v for v in cache.values()}

    key = os.environ.get("SERPAPI_KEY", "").strip()
    deals_doc = load(os.path.join(ROOT, "deals.json"), {})
    routes = {(r["origin"], r["dest"]): r for r in deals_doc.get("routes", [])}
    status = {"checked_at": now.isoformat(timespec="seconds"), "ok": None, "message": "", "checks_this_run": 0}

    todo = []
    if "--route" in sys.argv:
        o, d = sys.argv[sys.argv.index("--route") + 1].split("-")
        if (o, d) in routes:
            todo = [routes[(o, d)]]
        else:
            print(f"No route {o}-{d} in deals.json")
            return 1
    elif not key:
        status.update(ok=None, message="SERPAPI_KEY is not set, so deals are not double-checked on Google Flights.")
    else:
        first_ever = not os.path.exists(usage_path)
        new = load(os.path.join(ROOT, "data/new_deals.json"), {})
        cfg = load(os.path.join(ROOT, "config.json"), {})
        if first_ever:
            best = sorted((r for r in routes.values() if r.get("deal")), key=lambda r: -r["pct"])[:1]
            todo = best
        elif not new.get("first_run"):
            todo = [r for r in new.get("deals", []) if worth_sending(r, cfg)]
        todo.sort(key=lambda r: -(r.get("pct") or 0))

    usage = load(usage_path, {})
    used = usage.get(month, 0)
    done = 0
    if todo and key:
        airports = airport_map()
        for r in todo:
            ident = (r["origin"], r["dest"], r["depart"], r["ret"])
            if ident in results:
                continue
            if done >= MAX_PER_RUN or used >= MONTH_CAP:
                print("Check limit reached, skipping the rest.")
                break
            try:
                v = check(r, key, airports)
            except Exception as e:
                status.update(ok=False, message=f"{r['origin']}-{r['dest']}: {e}")
                print("Check failed:", status["message"])
                break
            used += 1
            done += 1
            results[ident] = v
            cache[f"{ident[0]}-{ident[1]}-{ident[2]}-{ident[3]}"] = v
            print(f"  {r['origin']}-{r['dest']}: ours ${r['price']}, Google {v['google_price']} ({v['status']}, level {v['level']})")
            time.sleep(1)
        if status["ok"] is None and done:
            status.update(ok=True, message=f"{done} deal(s) checked.")
        usage[month] = used
        save(usage_path, usage)
    elif key and not os.path.exists(usage_path):
        usage[month] = used
        save(usage_path, usage)

    status["checks_this_run"] = done
    status["used_this_month"] = used
    save(cache_path, cache)
    save(status_path, status)
    apply(results, (os.path.join(ROOT, "deals.json"), "routes"), (os.path.join(ROOT, "data/new_deals.json"), "deals"))
    print(status["message"] or "Done.", f"({used} of {MONTH_CAP} checks used in {month})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
