#!/usr/bin/env python3
"""Fare Radar fetcher.

Pulls the cheapest recently found round-trip fares from each home airport
(Travelpayouts / Aviasales Data API), flags routes priced well below the
usual fare for that route, and writes:

  deals.json            everything the Fare Radar page shows
  data/history.json     daily lowest price per route (90 days), for "lowest seen"
  data/new_deals.json   deals that are new or cheaper since the last run (for alerts)

The API token is read from TP_TOKEN. In a Claude cloud session the network
proxy adds the token itself, so TP_TOKEN can be left unset there.
"""
import datetime as dt
import json
import os
import ssl
import statistics
import sys
import time
import urllib.parse
import urllib.request

ORIGINS = ["YVR", "MNL"]
API = "https://api.travelpayouts.com/aviasales/v3/get_latest_prices"
DATED_API = "https://api.travelpayouts.com/aviasales/v3/prices_for_dates"
AIRLINES_URL = "https://api.travelpayouts.com/data/en/airlines.json"
CITIES_URL = "https://api.travelpayouts.com/data/en/cities.json"
COUNTRIES_URL = "https://api.travelpayouts.com/data/en/countries.json"

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "data")
OUT = os.path.join(ROOT, "deals.json")

MIN_SAMPLES = 4      # fares needed on a route before a "usual" price is shown at all
DEAL_SAMPLES = 8     # fares needed before cached fares alone may flag a deal
ERROR_SAMPLES = 16   # fares needed before cached fares alone may cry error fare
DEAL_PCT = 20        # % below usual to count as a deal
HOT_PCT = 35
ERROR_PCT = 55
HISTORY_DAYS = 90
OPTIONS_CAP = 24     # date pairs kept per route, for the nearby-dates panel

MIDDLE_EAST = {"AE", "QA", "SA", "OM", "BH", "KW", "JO", "IL", "LB", "IQ", "IR", "YE", "SY"}
NORTH_AMERICA = {"US", "CA"}


def ssl_context():
    for var in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        path = os.environ.get(var)
        if path and os.path.exists(path):
            return ssl.create_default_context(cafile=path)
    return ssl.create_default_context()


CTX = ssl_context()


def get_json(url, tries=4):
    headers = {"Accept": "application/json", "User-Agent": "fare-radar/1.0"}
    token = os.environ.get("TP_TOKEN")
    if token:
        headers["X-Access-Token"] = token
    err = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, context=CTX, timeout=60) as r:
                return json.load(r)
        except Exception as e:  # network hiccup: back off and retry
            err = e
            time.sleep(2 ** i)
    raise RuntimeError(f"GET {url} failed: {err}")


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


def places():
    """City code -> [city, country, region]. Cached for 30 days."""
    cache = os.path.join(DATA, "places.json")
    if os.path.exists(cache) and time.time() - os.path.getmtime(cache) < 30 * 86400:
        return load(cache, {})
    countries = {c["code"]: c.get("name") or c["code"] for c in get_json(COUNTRIES_URL)}
    out = {}
    for c in get_json(CITIES_URL):
        cc = c.get("country_code") or ""
        out[c["code"]] = [c.get("name") or c["code"], countries.get(cc, cc), region(cc, c.get("time_zone") or "")]
    save(cache, out)
    return out


def region(cc, tz):
    if cc in MIDDLE_EAST:
        return "Middle East"
    if cc in NORTH_AMERICA:
        return "Oceania & Pacific" if tz.startswith("Pacific/") else "North America"
    top = tz.split("/")[0]
    return {
        "Asia": "Asia", "Indian": "Asia", "Europe": "Europe", "Atlantic": "Europe",
        "America": "Latin America", "Africa": "Africa",
        "Australia": "Oceania & Pacific", "Pacific": "Oceania & Pacific",
    }.get(top, "Other")



def airline_names():
    """IATA code -> airline name. Cached for 30 days."""
    cache = os.path.join(DATA, "airlines.json")
    if os.path.exists(cache) and time.time() - os.path.getmtime(cache) < 30 * 86400:
        return load(cache, {})
    out = {}
    for a in get_json(AIRLINES_URL):
        if a.get("code") and a.get("name"):
            out[a["code"]] = a["name"]
    save(cache, out)
    return out


def flight_details(origin):
    """(dest, depart, return) -> airline, flight number, real airports, booking link.

    get_latest_prices carries no airline, and baggage fees are per airline, so this second
    bulk call fills that in. It is one request per home airport and matched every best fare
    on the routes tested.
    """
    q = urllib.parse.urlencode({"origin": origin, "currency": "usd", "one_way": "false",
                                "limit": 1000, "sorting": "price", "group_by": "none"})
    try:
        d = get_json(f"{DATED_API}?{q}")
    except Exception as e:
        print(f"  could not get flight details for {origin}: {e}")
        return {}
    out = {}
    for x in d.get("data") or []:
        key = (x["destination"], (x.get("departure_at") or "")[:10], (x.get("return_at") or "")[:10])
        out[key] = {"airline": x.get("airline") or "", "flight": x.get("flight_number") or "",
                    "from_ap": x.get("origin_airport") or "", "to_ap": x.get("destination_airport") or "",
                    "link": x.get("link") or ""}
    return out


def judge(price, fares, n, gbase):
    """Work out the usual price for a route, and whether this fare is a deal.

    Google's own typical price range wins when we have one. A median of cached fares is
    built from whatever other people happened to search, so on a thin route it means
    nothing, and a route judged on cached fares alone has to clear a much higher bar.
    Returns (typical, pct below typical, basis, deal tier or None).
    """
    grange = (gbase or {}).get("typical")
    if grange:
        typical, basis = round((grange[0] + grange[1]) / 2), "google"
    elif n >= MIN_SAMPLES:
        typical, basis = statistics.median(f["price"] for f in fares), "cache"
    else:
        return None, 0, None, None

    pct = round((1 - price / typical) * 100) if typical else 0
    if pct < DEAL_PCT:
        return typical, pct, basis, None

    tier = "error" if pct >= ERROR_PCT else "hot" if pct >= HOT_PCT else "deal"
    if basis == "google":
        # and it has to beat the bottom of the range Google calls normal
        deal = tier if price < grange[0] else None
    elif n < DEAL_SAMPLES:
        deal = None
    elif tier == "error" and n < ERROR_SAMPLES:
        deal = "hot"   # too few fares behind it to call an error fare
    else:
        deal = tier
    return typical, pct, basis, deal


def fetch_fares(extra):
    """All cached fares matching `extra` (origin / destination / one_way), paged."""
    rows, page = [], 1
    while page <= 10:
        q = urllib.parse.urlencode(dict(extra, currency="usd", period_type="year",
                                        limit=1000, sorting="price", page=page))
        d = get_json(f"{API}?{q}")
        if not d.get("success"):
            raise RuntimeError(f"{extra} page {page}: {d.get('error')}")
        batch = d.get("data") or []
        rows += batch
        if len(batch) < 1000:
            break
        page += 1
    return rows


def fetch_origin(origin):
    return fetch_fares({"origin": origin, "one_way": "false"})


def collect_oneways(rows, key, tomorrow, exclude):
    """code -> one-way fares, economy only, departing from tomorrow on."""
    out = {}
    for x in rows:
        if x.get("trip_class") != 0 or not x.get("actual", True):
            continue
        day = x["depart_date"][:10]
        code = x[key]
        if day < tomorrow or code == exclude:
            continue
        out.setdefault(code, []).append(
            {"date": day, "price": x["value"], "stops": x.get("number_of_changes", 0),
             "gate": x.get("gate") or "", "found": x.get("found_at") or ""})
    return out


def nights_between(a, b):
    return (dt.date.fromisoformat(b) - dt.date.fromisoformat(a)).days


def oneway_section(rt_all, place, tomorrow):
    """For each destination with a one-way fare out of a home airport, find the
    cheapest outbound + return pair (2 to 60 nights) and compare it with the
    cheapest round trip of similar length (within 10 nights)."""
    result = []
    for origin in ORIGINS:
        outs = collect_oneways(fetch_fares({"origin": origin, "one_way": "true"}), "destination", tomorrow, origin)
        backs = collect_oneways(fetch_fares({"destination": origin, "one_way": "true"}), "origin", tomorrow, origin)
        for dest, o_list in outs.items():
            o_list.sort(key=lambda f: (f["price"], f["date"]))
            b_list = sorted(backs.get(dest, []), key=lambda f: (f["price"], f["date"]))
            combo = None
            for a in o_list:
                for b in b_list:
                    n = nights_between(a["date"], b["date"])
                    if 2 <= n <= 60:
                        total = a["price"] + b["price"]
                        if combo is None or total < combo["total"]:
                            combo = {"total": total, "out_price": a["price"], "ret_price": b["price"],
                                     "out_date": a["date"], "ret_date": b["date"], "nights": n}
            rts = rt_all.get((origin, dest), [])
            ref = None
            if combo:
                sims = [f["price"] for f in rts if abs(nights_between(f["depart"], f["ret"]) - combo["nights"]) <= 10]
                ref = min(sims) if sims else None
            saves = round((1 - combo["total"] / ref) * 100) if combo and ref else None
            city, country, reg = place.get(dest, [dest, "", "Other"])
            result.append({
                "origin": origin, "dest": dest, "city": city, "country": country, "region": reg,
                "out": {k: o_list[0][k] for k in ("date", "price", "stops", "found")},
                "back": ({k: b_list[0][k] for k in ("date", "price", "stops", "found")} if b_list else None),
                "combo": combo, "rt_ref": ref, "rt_best": min((f["price"] for f in rts), default=None),
                "saves": saves, "beats": saves is not None and saves >= 5,
            })
    return result


def main():
    now = dt.datetime.now(dt.timezone.utc)
    today = now.date().isoformat()
    tomorrow = (now + dt.timedelta(days=1)).date().isoformat()
    place = places()
    history = load(os.path.join(DATA, "history.json"), {})
    baselines = load(os.path.join(DATA, "baselines.json"), {})
    names = airline_names()
    watch = load(os.path.join(ROOT, "config.json"), {}).get("watch", [])
    previous = {(r["origin"], r["dest"]): r for r in load(OUT, {}).get("routes", []) if r.get("deal") or r.get("watch_hit")}

    routes = []
    rt_all = {}
    for origin in ORIGINS:
        details = flight_details(origin)
        by_dest = {}
        for x in fetch_origin(origin):
            if x.get("trip_class") != 0 or not x.get("actual", True) or not x.get("return_date"):
                continue
            dep, ret = x["depart_date"][:10], x["return_date"][:10]
            if dep < tomorrow or ret < dep or x["destination"] == origin:
                continue
            by_dest.setdefault(x["destination"], []).append(
                {"depart": dep, "ret": ret, "price": x["value"], "stops": x.get("number_of_changes", 0),
                 "gate": x.get("gate") or "", "found": x.get("found_at") or ""})

        for dest, fares in by_dest.items():
            fares.sort(key=lambda f: (f["price"], f["depart"]))
            rt_all[(origin, dest)] = fares
            best = fares[0]
            n = len(fares)
            key = f"{origin}-{dest}"
            gbase = baselines.get(key)
            det = details.get((dest, best["depart"], best["ret"]), {})
            typical, pct, basis, deal = judge(best["price"], fares, n, gbase)

            h = history.setdefault(key, {})
            h[today] = min(best["price"], h.get(today, best["price"]))
            low90 = min(h.values())

            options, seen = [], set()
            for f in fares:
                if (f["depart"], f["ret"]) in seen:
                    continue
                seen.add((f["depart"], f["ret"]))
                opt = {k: f[k] for k in ("depart", "ret", "price", "stops")}
                opt["nights"] = nights_between(f["depart"], f["ret"])
                options.append(opt)
                if len(options) == OPTIONS_CAP:
                    break

            city, country, reg = place.get(dest, [dest, "", "Other"])
            routes.append({
                "origin": origin, "dest": dest, "city": city, "country": country, "region": reg,
                "price": best["price"], "typical": typical, "pct": pct, "n": n, "deal": deal,
                "basis": basis,
                "gbase": ({k: gbase.get(k) for k in ("price", "level", "typical", "checked_at")}
                          if basis == "google" else None),
                "depart": best["depart"], "ret": best["ret"], "stops": best["stops"],
                "gate": best["gate"], "found": best["found"], "low90": low90, "options": options,
                "nights": nights_between(best["depart"], best["ret"]),
                "airline": det.get("airline", ""), "airline_name": names.get(det.get("airline", ""), ""),
                "from_ap": det.get("from_ap", ""), "to_ap": det.get("to_ap", ""),
                "book": ("https://www.aviasales.com" + det["link"]) if det.get("link") else "",
                "watch_hit": any(w.get("dest") == dest and w.get("origin", "any") in ("any", origin)
                                 and (w.get("max_usd") is None or best["price"] <= w["max_usd"]) for w in watch),
            })

    cutoff = (now - dt.timedelta(days=HISTORY_DAYS)).date().isoformat()
    history = {k: {d: p for d, p in v.items() if d >= cutoff} for k, v in history.items()}
    history = {k: v for k, v in history.items() if v}

    new = []
    for r in routes:
        if not (r["deal"] or r["watch_hit"]):
            continue
        prev = previous.get((r["origin"], r["dest"]))
        if prev is None or r["price"] <= prev["price"] * 0.95:
            new.append(r)
    new.sort(key=lambda r: -r["pct"])

    oneways = oneway_section(rt_all, place, tomorrow)

    judged = {b: sum(1 for r in routes if r["basis"] == b) for b in ("google", "cache", None)}
    save(OUT, {"generated_at": now.isoformat(timespec="seconds"), "origins": ORIGINS,
               "currency": "USD", "source": "Travelpayouts (Aviasales) Data API", "routes": routes,
               "judged": {"google": judged["google"], "cache": judged["cache"], "unknown": judged[None]},
               "oneways": oneways})
    save(os.path.join(DATA, "history.json"), history)
    save(os.path.join(DATA, "new_deals.json"), {"generated_at": now.isoformat(timespec="seconds"),
                                                "first_run": not previous, "deals": new})

    deals = [r for r in routes if r["deal"]]
    print(f"{len(routes)} routes, {len(deals)} deals, {len(new)} new or cheaper since last run")
    print(f"judged on a Google price range: {judged['google']}, on cached fares: {judged['cache']}, "
          f"too few fares to judge: {judged[None]}")
    wins = [o for o in oneways if o["beats"]]
    print(f"{len(oneways)} one-way routes, {sum(1 for o in oneways if o['combo'])} with a usable pair, "
          f"{len(wins)} pairs beat the round trip")
    for o in sorted(wins, key=lambda o: -o["saves"]):
        c = o["combo"]
        print(f"  {o['origin']}-{o['dest']} {o['city']}: ${c['out_price']}+${c['ret_price']}=${c['total']} "
              f"({c['out_date']}..{c['ret_date']}) vs round trip ${o['rt_ref']}, saves {o['saves']}%")
    for r in sorted(deals, key=lambda r: -r["pct"])[:15]:
        print(f"  {r['origin']}-{r['dest']:<4} {r['city'][:18]:<18} ${r['price']:>5} vs ${r['typical']:>7} "
              f"-{r['pct']}%  {r['depart']}..{r['ret']}  n={r['n']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
