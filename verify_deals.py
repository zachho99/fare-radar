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

Run with --scan instead and it does a different job: it refreshes a weekly price baseline
for the routes listed under "scan" in config.json, writing data/baselines.json. fetch_deals.py
then judges those routes against Google's own typical price range rather than a median of
cached fares, which is what stops thin routes producing fake deals.

Needs the SERPAPI_KEY environment variable (a GitHub repository secret).
Run with --calendar to price the days either side of each top deal's dates, which is what
the page's nearby-dates panel shows. Run with --route YVR-TYO to check one route right now.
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

# --scan builds a price baseline for the routes listed under "scan" in config.json, so
# fetch_deals.py can judge those routes against Google's own typical price range instead
# of a median of cached fares. One search per route per week.
SCAN_PER_RUN = 4
SCAN_EVERY_DAYS = 7
SCAN_RESERVE = 40     # searches of the month cap held back for checking real deals
SCAN_OUT_DAYS = 56    # how far ahead the sample trip departs
SCAN_NIGHTS = 14      # how long the sample trip lasts

# --calendar prices the days around a deal's own dates, holding the trip length fixed, so the
# page can answer "what would leaving a day or two either side cost". One search covers a whole
# range of departure dates, so this is cheap per route but still rationed.
CAL_PER_RUN = 2
CAL_MONTH_CAP = 60    # searches a month allowed for calendars
CAL_DAYS = 7          # reuse a calendar for this long
CAL_SPAN = 7          # days either side of the deal's departure date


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


def google_flights(origin, dest, depart, ret, key, airports):
    """One Google Flights round-trip search through SerpApi. Costs one search."""
    arrival = ",".join(airports.get(dest, [dest]))
    q = urllib.parse.urlencode({
        "engine": "google_flights", "departure_id": origin, "arrival_id": arrival,
        "outbound_date": depart, "return_date": ret, "type": 1,
        "currency": "USD", "hl": "en", "adults": 1, "api_key": key})
    return get_json(f"{SERP}?{q}")


def no_results(d):
    """True when Google simply found no flights. Raises on a real API error."""
    if not d.get("error") or d.get("best_flights") or d.get("other_flights"):
        return False
    msg = str(d["error"])
    if "hasn't returned any results" in msg or "no results" in msg.lower():
        return True
    raise RuntimeError(msg[:200])


def prices_and_insights(d):
    prices = [f["price"] for f in (d.get("best_flights") or []) + (d.get("other_flights") or []) if f.get("price")]
    ins = d.get("price_insights") or {}
    rng = ins.get("typical_price_range")
    ok = (isinstance(rng, list) and len(rng) == 2
          and all(isinstance(v, (int, float)) and v > 0 for v in rng) and rng[0] <= rng[1])
    return prices, ins.get("price_level"), (rng if ok else None)


def check(route, key, airports):
    """Ask Google Flights about one route and dates. Returns a result dict."""
    d = google_flights(route["origin"], route["dest"], route["depart"], route["ret"], key, airports)
    return interpret(route, d)


def interpret(route, d):
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    res = {"origin": route["origin"], "dest": route["dest"], "depart": route["depart"], "ret": route["ret"],
           "our_price": route["price"], "checked_at": now, "google_price": None, "level": None,
           "typical": None, "status": "none"}
    if no_results(d):
        return res
    prices, res["level"], res["typical"] = prices_and_insights(d)
    if prices:
        res["google_price"] = min(prices)
        res["status"] = "confirmed" if res["google_price"] <= route["price"] * TOLERANCE else "higher"
    return res


def scan_dates(now):
    out = (now + dt.timedelta(days=SCAN_OUT_DAYS)).date()
    return out.isoformat(), (out + dt.timedelta(days=SCAN_NIGHTS)).isoformat()


def baseline(origin, dest, key, airports, now):
    """Google's own price and typical price range for a sample trip on one route."""
    depart, ret = scan_dates(now)
    d = google_flights(origin, dest, depart, ret, key, airports)
    price, level, typical = None, None, None
    if not no_results(d):
        prices, level, typical = prices_and_insights(d)
        price = min(prices) if prices else None
    return {"origin": origin, "dest": dest, "depart": depart, "ret": ret, "price": price,
            "level": level, "typical": typical, "checked_at": now.isoformat(timespec="seconds")}


def scan_list():
    """Routes to keep a baseline for, from config.json, as (origin, dest) pairs."""
    out = []
    for item in load(os.path.join(ROOT, "config.json"), {}).get("scan", []):
        parts = str(item).upper().replace("_", "-").split("-")
        if len(parts) == 2 and all(p.strip() for p in parts):
            pair = (parts[0].strip(), parts[1].strip())
            if pair not in out:
                out.append(pair)
    return out


def write_status(updates):
    """Merge into data/serpapi_status.json, so --scan and the deal check do not erase each other."""
    path = os.path.join(DATA, "serpapi_status.json")
    st = load(path, {})
    st.update(updates)
    save(path, st)


def run_scan(key, now, month):
    path = os.path.join(DATA, "baselines.json")
    base = load(path, {})
    routes = scan_list()
    if not routes:
        print('No "scan" routes in config.json, nothing to baseline.')
        return 0

    # forget baselines for routes that have been taken out of the scan list
    base = {k: v for k, v in base.items() if tuple(k.split("-")) in set(routes)}

    # Only scan routes the fare data actually carries. A baseline for anything else can never
    # be matched to a route, so it would burn a search every week for nothing. This also
    # catches an airport code written where the fare data uses a city code, YYZ for YTO say.
    known = {(r["origin"], r["dest"]) for r in load(os.path.join(ROOT, "deals.json"), {}).get("routes", [])}
    if known:
        for o, d in [p for p in routes if p not in known]:
            print(f"  skipping {o}-{d}: no cached fares on that route, so a baseline could not be used")
        routes = [p for p in routes if p in known]
        if not routes:
            print("None of the scan routes have cached fares yet.")
            return 0

    usage_path = os.path.join(DATA, "serpapi_usage.json")
    usage = load(usage_path, {})
    used = usage.get(month, 0)
    budget = MONTH_CAP - SCAN_RESERVE
    stale = (now - dt.timedelta(days=SCAN_EVERY_DAYS)).isoformat(timespec="seconds")
    due = [p for p in routes if base.get(f"{p[0]}-{p[1]}", {}).get("checked_at", "") < stale]
    due.sort(key=lambda p: base.get(f"{p[0]}-{p[1]}", {}).get("checked_at", ""))

    if not key:
        print("SERPAPI_KEY is not set, so no baselines were refreshed.")
        write_status({"scan": {"checked_at": now.isoformat(timespec="seconds"), "ok": None,
                               "message": "SERPAPI_KEY is not set, so routes are judged on cached fares only.",
                               "checks_this_run": 0, "routes": len(routes), "due": len(due)}})
        return 0

    done, msg = 0, ""
    airports = airport_map() if due else {}
    for origin, dest in due:
        if done >= SCAN_PER_RUN:
            break
        if used >= budget:
            msg = f"Scan budget for {month} is used up ({used} of {budget}), holding the rest back for deal checks."
            print(msg)
            break
        try:
            b = baseline(origin, dest, key, airports, now)
        except Exception as e:
            msg = f"{origin}-{dest}: {e}"
            print("Baseline failed:", msg)
            break
        used += 1
        done += 1
        base[f"{origin}-{dest}"] = b
        rng = f"{b['typical'][0]}-{b['typical'][1]}" if b["typical"] else "no range"
        print(f"  {origin}-{dest}: Google ${b['price']}, typical {rng}, level {b['level']}")
        time.sleep(1)

    usage[month] = used
    save(usage_path, usage)
    save(path, base)
    write_status({"scan": {"checked_at": now.isoformat(timespec="seconds"), "ok": not msg,
                           "message": msg or f"{done} baseline(s) refreshed.", "checks_this_run": done,
                           "routes": len(routes), "due": len(due) - done},
                  "used_this_month": used})
    with_range = sum(1 for v in base.values() if v.get("typical"))
    print(f"{done} refreshed, {len(due) - done} still due. "
          f"{with_range} of {len(routes)} scan routes have a Google price range. "
          f"({used} of {MONTH_CAP} searches used in {month})")
    return 0




def one_airport(code, ap, airports):
    """One airport code for the calendar engine.

    It takes a single airport: a comma-joined list such as "HND,NRT" is accepted and then returns
    no dates at all, silently, which is why every multi-airport city used to come back empty.
    Prefer the airport the fare actually uses, which the deal carries over from prices_for_dates,
    so the grid prices the same flight the row shows. Fall back to the city's first airport.
    """
    if ap and len(ap) == 3 and ap.isalpha():
        return ap.upper()
    return (airports.get(code) or [code])[0]


def calendar(origin, dest, depart, ret, key, now, dep_id, arr_id):
    """Prices for each departure date around `depart`, at the same trip length."""
    nights = (dt.date.fromisoformat(ret) - dt.date.fromisoformat(depart)).days
    first = max(dt.date.fromisoformat(depart) - dt.timedelta(days=CAL_SPAN),
                (now + dt.timedelta(days=1)).date())
    last = dt.date.fromisoformat(depart) + dt.timedelta(days=CAL_SPAN)
    q = urllib.parse.urlencode({
        "engine": "google_flights_calendar", "departure_id": dep_id, "arrival_id": arr_id,
        "date_range_start": first.isoformat(), "date_range_end": last.isoformat(),
        "outbound_date": depart, "return_date": ret, "type": 1,
        "currency": "USD", "hl": "en", "adults": 1, "api_key": key})
    d = get_json(f"{SERP}?{q}")
    rows = []
    for x in d.get("prices") or []:
        if x.get("price") and x.get("outbound_date"):
            rows.append({"d": x["outbound_date"], "r": x.get("return_date") or "",
                         "p": x["price"], "low": bool(x.get("low_price"))})
    rows.sort(key=lambda r: r["d"])
    return {"origin": origin, "dest": dest, "nights": nights, "depart": depart, "ret": ret,
            "from_ap": dep_id, "to_ap": arr_id,
            "checked_at": now.isoformat(timespec="seconds"), "prices": rows}


def watched(r, watch):
    """A route on the watchlist, whether or not its price is under the limit set there.

    Deliberately looser than fetch_deals' watch_hit, which also requires the fare to beat max_usd.
    The point of a watchlist calendar is to see nearby dates for somewhere you care about even on
    the days it is not cheap, which is exactly when watch_hit is false.
    """
    return any(w.get("dest") == r["dest"] and w.get("origin", "any") in ("any", r["origin"])
               for w in watch)


def still_good(cur, r, dep_id, arr_id):
    """True when a stored calendar need not be bought again for this fare.

    The grid is built at one trip length, around one departure date, for one airport pair, so it
    stops answering if the cheapest fare moves away from any of those. Comparing against the grid's
    real first and last date matters because `calendar` clips the near end to tomorrow. An empty
    grid means Google had nothing, and buying it again the same week would not change that, so it
    counts as good; the airport check is what lets grids emptied by the old comma-joined arrival_id
    refetch once instead of sitting empty for a week.
    """
    if not cur or cur.get("nights") != r.get("nights"):
        return False
    rows = cur.get("prices") or []
    if "to_ap" in cur:
        if (cur.get("from_ap"), cur.get("to_ap")) != (dep_id, arr_id):
            return False
    elif not rows:
        return False   # written before airports were recorded, and empty: almost certainly the bug
    return True if not rows else rows[0]["d"] <= r["depart"] <= rows[-1]["d"]


def run_calendars(key, now, month):
    """Fetch a nearby-dates calendar for watchlist routes first, then the best deals."""
    out_path = os.path.join(ROOT, "calendars.json")
    doc = load(out_path, {})
    cals = doc.get("routes", {}) if isinstance(doc, dict) else {}

    routes = load(os.path.join(ROOT, "deals.json"), {}).get("routes", [])
    watch = load(os.path.join(ROOT, "config.json"), {}).get("watch", [])
    picks = sorted([r for r in routes if watched(r, watch)], key=lambda r: -(r.get("pct") or 0))
    deals = sorted([r for r in routes if r.get("deal")], key=lambda r: -(r.get("pct") or 0))

    # Watchlist first, then the biggest deals, each route once. CAL_DAYS keeps the watchlist from
    # starving the deals: once its calendars are fresh they are skipped for a week.
    queue, seen = [], set()
    for r in picks + deals:
        k = (r["origin"], r["dest"])
        if k not in seen:
            seen.add(k)
            queue.append(r)

    # forget calendars for routes that are neither watched nor a deal, so the file cannot grow forever
    live = {f"{r['origin']}-{r['dest']}" for r in queue}
    cals = {k: v for k, v in cals.items() if k in live}

    if not key:
        save(out_path, {"generated_at": now.isoformat(timespec="seconds"), "routes": cals,
                        "note": "SERPAPI_KEY is not set, so no nearby-date prices were fetched."})
        print("SERPAPI_KEY is not set, so no date calendars were fetched.")
        return 0

    usage_path = os.path.join(DATA, "serpapi_usage.json")
    usage = load(usage_path, {})
    used = usage.get(month, 0)
    spent = load(os.path.join(DATA, "calendar_usage.json"), {}).get(month, 0)
    stale = (now - dt.timedelta(days=CAL_DAYS)).isoformat(timespec="seconds")

    done, msg = 0, ""
    airports = airport_map()
    for r in queue:
        k = f"{r['origin']}-{r['dest']}"
        dep_id = one_airport(r["origin"], r.get("from_ap"), airports)
        arr_id = one_airport(r["dest"], r.get("to_ap"), airports)
        cur = cals.get(k)
        if cur and cur.get("checked_at", "") >= stale and still_good(cur, r, dep_id, arr_id):
            continue
        if done >= CAL_PER_RUN:
            break
        if spent >= CAL_MONTH_CAP or used >= MONTH_CAP:
            msg = f"Calendar budget for {month} is used up ({spent} of {CAL_MONTH_CAP})."
            print(msg)
            break
        try:
            cals[k] = calendar(r["origin"], r["dest"], r["depart"], r["ret"], key, now, dep_id, arr_id)
        except Exception as e:
            msg = f"{k}: {e}"
            print("Calendar failed:", msg)
            break
        used += 1
        spent += 1
        done += 1
        rows = cals[k]["prices"]
        cheap = min(rows, key=lambda x: x["p"]) if rows else None
        print(f"  {k}: {len(rows)} dates at {cals[k]['nights']} nights via {dep_id}-{arr_id}"
              + (f", cheapest ${cheap['p']} on {cheap['d']}" if cheap else "")
              + (" [watchlist]" if watched(r, watch) else ""))
        time.sleep(1)

    usage[month] = used
    save(usage_path, usage)
    save(os.path.join(DATA, "calendar_usage.json"), {month: spent})
    save(out_path, {"generated_at": now.isoformat(timespec="seconds"), "routes": cals,
                    "span_days": CAL_SPAN, "note": msg})
    write_status({"calendars": {"checked_at": now.isoformat(timespec="seconds"), "ok": not msg,
                                "message": msg or f"{done} calendar(s) fetched.",
                                "fetched_this_run": done, "used_this_month": spent,
                                "routes_covered": len(cals)}})
    print(f"{done} fetched, {len(cals)} routes have nearby-date prices "
          f"({spent} of {CAL_MONTH_CAP} calendar searches used in {month})")
    return 0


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
    if "--calendar" in sys.argv:
        return run_calendars(os.environ.get("SERPAPI_KEY", "").strip(), now, month)
    if "--scan" in sys.argv:
        return run_scan(os.environ.get("SERPAPI_KEY", "").strip(), now, month)

    cache_path = os.path.join(DATA, "verified.json")
    usage_path = os.path.join(DATA, "serpapi_usage.json")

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
    write_status(status)
    apply(results, (os.path.join(ROOT, "deals.json"), "routes"), (os.path.join(ROOT, "data/new_deals.json"), "deals"))
    print(status["message"] or "Done.", f"({used} of {MONTH_CAP} checks used in {month})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
