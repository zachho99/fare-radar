# Fare Radar

Flight deal tracker for Vancouver (YVR) and Manila (MNL).

Three times a day a GitHub Action pulls the cheapest round-trip fares travelers recently
found from each home airport (Travelpayouts / Aviasales Data API), marks routes priced
well under that route's usual fare, emails new deals through Gmail, and republishes the
page on GitHub Pages.

## Files

- `fetch_deals.py` gets fares and finds deals. Writes `deals.json` and `data/`.
- `notify.py` emails new deals. `python3 notify.py --dry-run` prints the email instead.
- `config.json` sets what gets emailed (set `"email": true` to turn email alerts back on): minimum savings, deal types, and watched places
  (`dest` is a city code such as `TYO`, `SEL`, `LON`; `max_usd` is your target price in USD).
- `index.html` is the page. It reads `deals.json`.
- `.github/workflows/fare-check.yml` is the schedule.

## Repository secrets (Settings > Secrets and variables > Actions)

| Name | Value |
| --- | --- |
| `TP_TOKEN` | Travelpayouts API token |
| `GMAIL_USER` | Gmail address that sends the alerts |
| `GMAIL_APP_PASSWORD` | Gmail app password for that address |
| `ALERT_TO` | Where alerts go (optional, defaults to `GMAIL_USER`) |
| `SERPAPI_KEY` | SerpApi key for the Google Flights check (optional) |

## One-way pairs

The One-way tab takes the cheapest one-way fares out of each home airport and the cheapest
one-way fares back into it. For each destination it finds the cheapest outbound plus return
pair (2 to 60 nights) and compares it with the cheapest round trip of similar length
(within 10 nights). A pair that is at least 5% cheaper is marked as a win. One-way data is
much thinner than round-trip data, so many routes have no usable pair, and most pairs lose.

## Deal sites

`fetch_feeds.py` reads the public RSS feeds of Flytrippers, The Flight Deal and Fly4Free, keeps posts that mention Vancouver or Manila, and writes `feeds.json`. Only the
headline and link are stored, and each post opens on its own site. Posts are also added to the
alert email (never older than 36 hours). Some sites block automated visits, so `feeds.json`
records whether each feed loaded, and the Deal sites tab shows it. Secret Flying and Reddit
were tried and block automated visits from GitHub, so they are not used. To add a feed, add it
to `FEEDS` in `fetch_feeds.py`.

## Google Flights double-check (optional)

`verify_deals.py` asks Google Flights (through SerpApi) whether a deal's price is still there
before it is emailed. It adds a check mark to confirmed deals on the page and a sentence to the
email. It needs a free SerpApi key saved as the repository secret `SERPAPI_KEY`. The free plan
allows 250 searches a month, so it checks at most 3 deals per run and 240 per month, reuses a
result for 3 days, and does nothing on the first run. Without the key it is skipped.

## How deals are judged

A route's usual price is the median of all fares found for it over the coming year
(at least 4 fares needed). A fare 20% or more under that is a Deal, 35% or more a Hot
deal, and 55% or more a Possible error fare. Prices are cached from recent searches,
so always confirm before booking.
