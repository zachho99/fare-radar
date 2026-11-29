#!/usr/bin/env python3
"""Email new Fare Radar deals through Gmail.

Reads data/new_deals.json (written by fetch_deals.py), data/new_curated.json
(written by fetch_feeds.py) and config.json, and emails what is worth hearing
about. Needs these environment variables (GitHub repository secrets):

  GMAIL_USER          the Gmail address that sends the email
  GMAIL_APP_PASSWORD  a Gmail app password for that address (not your normal password)
  ALERT_TO            where to send alerts (defaults to GMAIL_USER)
  SITE_URL            optional link to the Fare Radar page

Run with --dry-run to print the email instead of sending it.
"""
import datetime as dt
import html
import json
import os
import smtplib
import sys
import urllib.parse
from email.message import EmailMessage

ROOT = os.path.dirname(os.path.abspath(__file__))
RATES = {"CAD": 1.39, "PHP": 58.5}
LOCAL = {"YVR": "CAD", "MNL": "PHP"}
SYM = {"CAD": "CA$", "PHP": "₱"}
LABEL = {"error": "Possible error fare", "hot": "Hot deal", "deal": "Deal"}
CURATED_MAX_AGE_HOURS = 36   # never email an old post, even if a feed was down for a while
CURATED_MAX_ITEMS = 8


def load(name, default):
    try:
        with open(os.path.join(ROOT, name)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def local_price(r):
    cur = LOCAL.get(r["origin"])
    if not cur:
        return ""
    v = r["price"] * RATES[cur]
    v = round(v / 10) * 10 if cur == "PHP" else round(v)
    return f" (about {SYM[cur]}{v:,.0f})"


def gflights(r):
    q = f"Flights from {r['origin']} to {r['city']} on {r['depart']} through {r['ret']}"
    return "https://www.google.com/travel/flights?q=" + urllib.parse.quote(q)


def verify_line(r):
    """One sentence about the Google Flights double-check, or '' if the deal was not checked."""
    v = r.get("verify")
    if not v:
        return ""
    level = f" Google calls this price {v['level']}." if v.get("level") in ("low", "typical", "high") else ""
    if v["status"] == "confirmed":
        return f"Google Flights check: US${v['google_price']} today, so the fare looks real.{level}"
    if v["status"] == "higher":
        return (f"Google Flights check: shows US${v['google_price']} now, above the US${r['price']} we found. "
                f"The cheap fare may be gone.{level}")
    return "Google Flights check: no flights found for these dates. The fare may be gone."


def worth_sending(r, cfg):
    if r.get("watch_hit"):
        return True
    return r["deal"] in cfg.get("types", ["error", "hot", "deal"]) and r["pct"] >= cfg.get("min_pct", 30)


def recent_curated(dry):
    cur = load("data/new_curated.json", {})
    if cur.get("first_run") and not dry:
        return []
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=CURATED_MAX_AGE_HOURS)).isoformat(timespec="seconds")
    items = [i for i in cur.get("items", []) if i.get("published", "") >= cutoff]
    items.sort(key=lambda i: (i.get("error", False), i.get("published", "")), reverse=True)
    return items[:CURATED_MAX_ITEMS]


def main():
    dry = "--dry-run" in sys.argv
    cfg = load("config.json", {})
    if cfg.get("email", True) is False and not dry:
        print("Email alerts are turned off (\"email\": false in config.json).")
        return 0
    new = load("data/new_deals.json", {})
    deals = [] if (new.get("first_run") and not dry) else [r for r in new.get("deals", []) if worth_sending(r, cfg)]
    curated = recent_curated(dry)
    if not deals and not curated:
        print("Nothing new worth an email.")
        return 0

    plural = lambda n, w: f"{n} {w}{'s' if n != 1 else ''}"
    if deals:
        best = deals[0]
        subject = (f"Fare Radar: {plural(len(deals), 'new deal')}, "
                   f"best {best['origin']} to {best['city']} US${best['price']}"
                   + (f" (-{best['pct']}%)" if best["pct"] > 0 else ""))
        if curated:
            subject += f" + {len(curated)} from deal sites"
    else:
        subject = f"Fare Radar: {plural(len(curated), 'new post')} from deal sites about Vancouver or Manila"
    site = os.environ.get("SITE_URL", "")

    text = [subject, ""]
    rows = []
    for r in deals:
        stops = "nonstop" if r["stops"] == 0 else f"{r['stops']} stop{'s' if r['stops'] > 1 else ''}"
        kind = LABEL.get(r["deal"], "On your watchlist")
        usual = f"{r['pct']}% under the usual US${r['typical']:.0f}" if r.get("typical") and r["pct"] > 0 else "under your watchlist price"
        line = (f"{r['origin']} to {r['city']}, {r['country']}: US${r['price']}{local_price(r)} round trip, "
                f"{usual}. {r['depart']} to {r['ret']}, {stops}. {kind}.")
        extra = verify_line(r)
        text += [line] + ([extra] if extra else []) + [gflights(r), ""]
        rows.append(
            f"<tr><td style='padding:10px 0;border-top:1px solid #dde3ea'>"
            f"<b>{html.escape(r['origin'])} to {html.escape(r['city'])}</b> "
            f"<span style='color:#56657a'>{html.escape(r['country'])}</span><br>"
            f"<span style='font-size:20px;font-weight:700'>US${r['price']}</span>{html.escape(local_price(r))} "
            f"<span style='color:#0b7468;font-weight:700'>{html.escape(usual)}</span><br>"
            f"{html.escape(r['depart'])} to {html.escape(r['ret'])}, {stops} &middot; {kind}<br>"
            + (f"<span style='color:#56657a'>{html.escape(extra)}</span><br>" if extra else "")
            + f"<a href='{html.escape(gflights(r))}'>Check on Google Flights</a></td></tr>")

    crows = []
    if curated:
        text += ["From deal sites (written by people, so check each one):", ""]
    for i in curated:
        tag = "ERROR FARE. " if i.get("error") else ""
        text += [f"{tag}{i['title']} ({i['source']})", i["link"], ""]
        crows.append(
            f"<tr><td style='padding:10px 0;border-top:1px solid #dde3ea'>"
            + (f"<span style='color:#be2557;font-weight:700'>Error fare</span> " if i.get("error") else "")
            + f"<a href='{html.escape(i['link'])}'>{html.escape(i['title'])}</a><br>"
            f"<span style='color:#56657a'>{html.escape(i['source'])}</span></td></tr>")

    if site:
        text.append(f"All deals: {site}")
    text.append("Prices can change quickly. Confirm before booking.")

    sections = ""
    if deals:
        sections += (f"<h2 style='margin:0 0 8px'>{plural(len(deals), 'new flight deal')}</h2>"
                     f"<table style='width:100%;border-collapse:collapse'>{''.join(rows)}</table>")
    if curated:
        sections += (f"<h2 style='margin:16px 0 8px'>From deal sites</h2>"
                     f"<table style='width:100%;border-collapse:collapse'>{''.join(crows)}</table>")
    body = ("<div style='font-family:Arial,sans-serif;font-size:14px;color:#0e1a2b;max-width:560px'>"
            + sections
            + (f"<p><a href='{html.escape(site)}'>See every deal on Fare Radar</a></p>" if site else "")
            + "<p style='color:#56657a;font-size:12px'>Prices are the cheapest fares travelers recently found, or "
              "posts written by deal sites, and can change. Confirm before booking.</p></div>")

    if dry:
        print("\n".join(text))
        return 0

    user = os.environ.get("GMAIL_USER")
    password = os.environ.get("GMAIL_APP_PASSWORD")
    to = os.environ.get("ALERT_TO") or user
    if not user or not password:
        print("GMAIL_USER or GMAIL_APP_PASSWORD is not set, so no email was sent.")
        return 0

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"Fare Radar <{user}>"
    msg["To"] = to
    msg.set_content("\n".join(text))
    msg.add_alternative(body, subtype="html")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60) as s:
        s.login(user, password.replace(" ", ""))
        s.send_message(msg)
    print(f"Emailed {len(deals)} deals and {len(curated)} curated posts.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
