# Fare Radar

Flight deal tracker for Vancouver (YVR) and Manila (MNL).

Three times a day a GitHub Action pulls the cheapest round-trip fares travelers recently
found from each home airport (Travelpayouts / Aviasales Data API), marks routes priced
well under that route's usual fare, emails new deals through Gmail, and republishes the
page on GitHub Pages.

## Files

- `fetch_deals.py` gets fares and finds deals. Writes `deals.json` and `data/`.
- `notify.py` emails new deals. `python3 notify.py --dry-run` prints the email instead.
- `bags.json` is what you assume bags cost. Nothing fetches it, you edit it.
- `verify_deals.py` asks Google Flights about a route. `--scan` refreshes price baselines, `--calendar` prices nearby dates, no flag checks new deals.
- `config.json` holds the settings: `email` (set `true` to turn alerts back on), `scan` (routes to keep a
  Google price baseline for), and what gets emailed, which is minimum savings, deal types, and watched places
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

`fetch_feeds.py` reads the public RSS feeds of deal sites run by people, which is where error
fares usually turn up first, and writes `feeds.json`. Only the headline and link are stored, and
each post opens on its own site. Posts are also added to the alert email (never older than 36 hours).

A post is kept when it is about a flight **leaving** Vancouver or Manila. Checking the direction
matters: a feed covering a whole country otherwise fills the page with fares from Europe into
Manila, which are no use when you fly out of Manila. Routes are written as "Vancouver to Tokyo"
by some sites and "Seattle – Manila" by others, so both forms are read. A feed marked
`"all": True` in `FEEDS` is a site where every post is already a flight deal from a home airport,
so the headline does not have to name the city.

A feed may list more paths under `"alt"`. They are tried in turn, one quick attempt each, until
one parses, and `feeds.json` records which one worked. This is for sites whose feed path has to
be found by trying.

Some sites block automated visits and some publish no feed at all, so `feeds.json` records
whether each feed loaded and the Deal sites tab shows it. The comment above `FEEDS` in
`fetch_feeds.py` lists the sites already tried and why each was dropped, so the same dead ends
are not walked twice. Notably there is no working RSS feed for a Vancouver-only or Manila-only
deal site, so the feeds here are national or international ones filtered down to home departures.

To add a feed, add it to `FEEDS`. Feeds cannot be tested from a local checkout behind a
restricted network, and reaching a site locally would not prove GitHub's servers can reach it
anyway, so run the workflow and read the per-feed status. The run log also prints posts that
named a home city but were filtered out, which is how you spot a rule that has become too strict.

## Google Flights (optional)

Both jobs below need a free SerpApi key saved as the repository secret `SERPAPI_KEY`, and are
skipped without it. The free plan allows 250 searches a month and the two jobs share that budget,
capped at 240.

**`verify_deals.py --scan` builds price baselines.** For each route listed under `scan` in
`config.json` it asks Google Flights for a sample trip (departing 56 days out, 14 nights) and
stores the price and Google's own typical price range in `data/baselines.json`. One search per
route per week, 4 per run, and it stops at 200 searches a month so the other job always has some
left. This runs before `fetch_deals.py`, which then judges those routes against Google's range.

Write each route the way the fare data does, which is usually a **city** code rather than an
airport code: `YVR-YTO` not `YVR-YYZ`, `YVR-LON` not `YVR-LHR`. A route the fare data does not
carry is skipped with a line in the run log, so a wrong code or a route with no cached fares
shows up instead of quietly spending a search every week. Baselines for routes dropped from the
list are forgotten on the next scan.

**`verify_deals.py` with no flag double-checks deals.** It asks whether a deal's price is still
there, adds a check mark to confirmed deals on the page and a sentence to the email. At most 3
per run, a result is reused for 3 days, and it does nothing on the very first run.

## Nearby dates and trip length

Open a deal and the sheet shows two panels.

**Nearby dates** is the days either side of the deal's departure, at the same trip length, so you
can see whether leaving a day or two later is cheaper. This comes from Google Flights through
`verify_deals.py --calendar`, which uses the `google_flights_calendar` engine. One search prices a
whole range of departure dates, which makes it cheap per route, but it holds the trip length
fixed, so a different length needs another search. It is rationed to 2 routes a run and 60
searches a month, and a result is reused for 7 days. Routes without a calendar fall back to
showing whatever other dates the fare cache happens to hold, which is usually not the adjacent
days.

**Watchlist routes are served first**, then the biggest deals. A watched route qualifies on
destination alone, deliberately unlike `watch_hit` in `fetch_deals.py`, which also requires the
fare to beat your `max_usd`. The whole point of a watchlist calendar is to see nearby dates for
somewhere you care about on the days it is *not* cheap, which is exactly when `watch_hit` is
false. The 7-day reuse stops this starving the deals: once the watchlist has fresh calendars it is
skipped for a week. With four watched routes that costs roughly 17 of the 60 monthly searches.

**The calendar engine takes one airport, not a list.** Passing a comma-joined `arrival_id` such
as `HND,NRT` is accepted and then returns no dates at all, silently, which had left every
multi-airport city (Tokyo, Seoul, Toronto, Moscow, Taipei, Bangkok) with an empty grid while
single-airport cities worked fine. It now sends the airport the fare actually uses, which the deal
carries over from `prices_for_dates`, so the grid prices the same flight the row shows; failing
that, the city's first airport. The pair is stored on the calendar, and a change to it forces a
refetch.

A stored calendar is reused while the cheapest fare's departure date still falls inside the grid
it covers, not only while that date is unchanged. The grid is built at one trip length around one
departure, so it stops answering if the fare moves to a different trip length or outside the dates
it holds, and that is what triggers a refetch. This matters most for watched routes that are not
deals, where the cheapest date drifts constantly and date equality alone would buy a new calendar
nearly every run.

**Trip length** is the cheapest cached fare at each number of nights on that route, so you can see
what a longer or shorter trip costs. This is free, from fares already fetched, and sparse: the
cache only holds dates other travellers searched, around 2,000 fares over roughly 260 routes.

## Bag costs

`get_latest_prices` carries no baggage information, and Google's structured bag prices need a
separate paid search for every single itinerary, so **no bag figure here is fetched at run time.**
The Bags filter adds a stored estimate from `bags.json` to every fare and sorts on the total, which
is for comparing fares against each other rather than for knowing a real final price.

`bags.json` holds researched figures for the ten airlines that cover most of the feed, each with the
`basis` it was taken from, its `source` and a `confidence`. Everything else falls back to `assumed`.
Values are USD and cumulative, so `checked_2` is the total for two bags. Each entry is one of three
things, and the app shows them differently:

| In `bags.json` | Marked | Means |
| --- | --- | --- |
| a number | `est` | that fee is added to the fare |
| `0` with its own entry | `incl` | the fare includes it, nothing added |
| `0` from `assumed` | `free?` | assumed free, never checked for that airline |
| `null` | `?` | nobody could confirm it, nothing added, so the row may sort too cheap |

Three things keep any single number approximate, and they are why several entries are `null`:

- **Fare brand.** Air Canada Basic pays CA$90 for the first bag; Standard and Flex pay nothing.
- **Route group.** WestJet Econo includes the first bag to Asia and charges CA$45+ within Canada.
- **When you pay.** Prepaid online runs well below the airport counter everywhere.

There is a fourth, and it is the big one: **the airline on a deal is the cheapest fare's first
marketing carrier, not the whole itinerary.** That is why WestJet shows on Vancouver to Yerevan and
American on Vancouver to Cape Town. On a partner chain the bag rules that apply are usually the
long-haul operator's, so a per-airline figure is only a real guide on routes the airline flies
itself. Airline sites are blocked at the container's proxy, so the figures came from search results
reading those pages, cross-checked between outlets, and every Canadian and US carrier raised fees
during 2026, some twice. Re-check anything before you book on it, and edit the file when you find
the real number.

The airline comes from `prices_for_dates`, a second bulk call per home airport that
`get_latest_prices` cannot give, which also supplies the real airports (NRT rather than TYO) and a
booking link.

## How deals are judged

Two ways, depending on what we know about the route.

**With a Google baseline** (the routes under `scan` in `config.json`), the usual price is the
middle of Google's typical price range. A fare counts as a deal only if it is 20% or more under
that **and** beats the bottom of the range. This is the trustworthy path, and routes judged this
way are marked `G` on the page.

**Without one**, the usual price is the median of the fares other travellers found for that route
over the coming year, which is all the Aviasales cache gives us. On a thin route that median is
close to meaningless, so the bar is higher: 4 fares to show a usual price at all, 8 before
anything may be called a deal, and 16 before it may be called a possible error fare.

Either way, a fare 20% or more under usual is a Deal, 35% or more a Hot deal, and 55% or more a
Possible error fare. Prices are cached from recent searches, so always confirm before booking.
