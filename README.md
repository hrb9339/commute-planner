# Transit

**Door-to-door NYC subway planning on live MTA data, with alerts that follow you while you ride.**

Mainstream trip planners penalize transfers, so they often keep you on a slower train (e.g. staying on the R instead of switching to the D express at 36 St). Transit ranks routes purely by **predicted arrival at your door**, using real-time GTFS-realtime feeds. It then keeps re-planning while you ride, and sends a push notification when the best move changes.

<p align="center">
  <img src="docs/screenshots/plan.png" width="260" alt="Trip plan: leave in 7 min, R then D, switch at 36 St">
  &nbsp;
  <img src="docs/screenshots/ride.png" width="260" alt="Ride mode: verdict, stop timeline and route map">
  &nbsp;
  <img src="docs/screenshots/board.png" width="260" alt="Live arrivals board for Atlantic Av-Barclays Ctr">
</p>
<p align="center"><sub>Trip plan &nbsp;·&nbsp; Ride mode &nbsp;·&nbsp; Live arrivals board</sub></p>

## Why not just Google Maps?

> **Transit optimizes for earliest arrival and re-plans switches live during the ride.**

General-purpose planners optimize a *weighted cost*: travel time plus penalties for transfers and walking. They also hand you one plan before you leave. On the NYC subway that misses the decision riders actually face: **"Do I switch to the express at the next stop, or stay on?"** And the answer changes minute to minute with live train positions.

| | Typical trip planner | Transit |
|---|---|---|
| **Ranking** | Penalizes transfers, so a slower one-seat ride often wins | **Earliest arrival at your door, no transfer penalty**. Switching is shown with its exact time saved ("saves 6 min") and transfer slack ("1.5 min walk · 2 min spare") |
| **Same-platform switches** | Treated like any other transfer | Uses MTA `transfers.txt`: cross-platform switches (36 St, Atlantic Av, 59 St R↔D/N) cost **0 s**, walking transfers use MTA's minimums or your own timings |
| **After you board** | The plan is fixed when you leave | **Re-plans every 15 s on the server** as live predictions move. At every upcoming stop it asks "if I got off here, what's my best door time?" |
| **When things change** | You find out at the platform | **Lock-screen push alert:** "Change of plan: stay on the R, the D at 36 St is now 10 min late", or the reverse when switching becomes worth it |
| **Acting at the right moment** | Generic arrival reminders | "**Next stop: 36 St. Switch to the D**", sent as the train leaves the stop before |
| **Service alerts** | Every alert for a line | Only alerts for **your trains in your direction**. "Coney Island-bound Q" is ignored when your Q is heading to 96 St |
| **Alert noise** | n/a | **Hysteresis:** the plan changes only if another option is ≥ 60 s faster, so normal prediction jitter doesn't cause flip-flopping |

**Example.** Bay Ridge → Washington Sq. A planner that penalizes transfers says "stay on the R" (one seat). Transit sees from live data that an express D reaches 36 St one minute after your R. That's a 0-second cross-platform switch, and it gets you there several minutes earlier, so it says **R → D at 36 St**. If that D is delayed while you're riding, it pushes "Stay on the R" before you reach the platform.

---

## Features

- **Door-to-door routing on all lines.** Any address or place to any other, with up to 2 transfers. It searches all 8 MTA subway feeds with RAPTOR, with no transfer penalty, and keeps Pareto-optimal options (leave later / arrive earlier / fewer trains).
- **Leave-at and arrive-by.** "Leave in 7 min → arrive 8:43", with step-by-step walking, platform and transfer detail, plus "saves X min vs. staying on".
- **Ride mode.** Tap *I'm on this R*. The server tracks that train every 15 s and decides, at every upcoming stop, where to get off and what to catch. It shows a sideways stop timeline and a route map.
- **Push alerts with the phone locked:**
  - the plan changes;
  - a connection slips;
  - "Next stop: 36 St. Switch to the D" as the train leaves the stop before;
  - a new MTA service alert hits one of *your* trains, filtered by line **and direction**.
- **Live arrivals board.** Station complexes are merged (Atlantic Av = R31 + D24 + 235). *Near me* follows your GPS, and you can tap a train to see its next stops and transfers.
- **Accounts.** Email/password or Google sign-in. Saved trips, home and work sync across devices.
- **Installable PWA.** Runs as a home-screen app on iOS 16.4+ and Android, with Web Push. No app store.
- **Works underground with no signal.** The service worker keeps the app and the last board, plan and ride on the phone and serves them when the network is down or stalls (6 s; 12 s for plans), with a "No signal · saved at 9:15" note. Countdowns run off the phone clock and trains that have left are hidden.

## Tech stack

| Layer | Technology |
|---|---|
| Backend | Python 3, **Flask**, Gunicorn (1 worker, 4 threads) |
| Routing | Custom **RAPTOR** (round-based public transit routing) over live trip predictions |
| Real-time data | **MTA GTFS-realtime** (Protocol Buffers, `gtfs-realtime-bindings`): 8 subway feeds and the service-alerts feed |
| Static transit data | MTA static GTFS (`stops.txt`, `transfers.txt`, `routes.txt`), pre-extracted to JSON |
| Geo APIs | **Google Places API (New)**: autocomplete, text search, nearby search · **Google Routes API**: `computeRouteMatrix` for walking times |
| Database | **PostgreSQL** (Neon serverless) via SQLAlchemy Core + psycopg 3; SQLite fallback for local dev |
| Auth | Session cookies (Flask, signed), scrypt password hashing (Werkzeug), **Google Identity Services** (ID-token verification, redirect mode) |
| Notifications | **Web Push** (VAPID, `pywebpush`) through Apple and Google push services, received by a service worker |
| Frontend | Vanilla JavaScript + CSS in a single HTML file (no framework, no build step), PWA manifest |
| Maps | **MapLibre GL JS** with OpenFreeMap vector tiles, restyled to a flat black basemap |
| Hosting | **Render** (free web service, Blueprint `render.yaml`), cron keep-alive |
| Testing | Offline simulation suite with fake GTFS feeds and a fake clock (47 checks), plus Playwright UI runs |

## Architecture

```mermaid
flowchart LR
  subgraph Client["PWA (iPhone / Android / desktop)"]
    UI["index.html<br/>vanilla JS UI"]
    SW["sw.js<br/>service worker"]
    ML["MapLibre GL<br/>ride map"]
  end

  subgraph Server["Flask app on Render (gunicorn, 1 worker)"]
    API["REST API<br/>/api/*  (session-gated)"]
    AUTH["accounts.py<br/>auth, users, rate limits"]
    FEED["Feed layer<br/>parallel fetch, 20 s TTL cache"]
    RAPTOR["router.py<br/>RAPTOR, ride decisions,<br/>station complexes"]
    WATCH["Ride watcher thread<br/>re-plan every 15 s"]
    PUSH["Web Push sender<br/>VAPID"]
  end

  MTA[("MTA GTFS-rt<br/>8 subway feeds + alerts")]
  GOOG[("Google Places (New)<br/>+ Routes API")]
  DB[("Neon PostgreSQL")]
  TILES[("OpenFreeMap<br/>vector tiles")]
  APNS[("Apple / Google<br/>push services")]

  UI -- "fetch JSON" --> API
  API --> AUTH --> DB
  API --> RAPTOR
  RAPTOR --> FEED --> MTA
  RAPTOR -- "geocode, walk matrix (cached)" --> GOOG
  WATCH --> RAPTOR
  WATCH --> PUSH --> APNS --> SW
  ML --> TILES
```

**Request path (planning a trip).** The client sends From/To. The server geocodes both (Places API, cached) and finds up to 8 stations within 1.2 km of each end. It gets walking times from one Routes `computeRouteMatrix` call (cached), then runs RAPTOR over the current trip snapshot. The result is a list of journeys, each with its legs, platforms and transfer slack.

**Ride path (background).** Rides live in memory. A daemon thread re-evaluates each active ride every 15 s against fresh feeds. It then diffs the new decision against the last one it sent, and pushes only meaningful changes.

```mermaid
sequenceDiagram
  participant P as Phone (PWA)
  participant S as Flask server
  participant M as MTA feeds
  participant A as Push service

  P->>S: POST /api/rides {train, dst, board, push subscription}
  loop every 15 s
    S->>M: fetch feeds (shared 20 s cache)
    S->>S: ride_decisions(): best door time for getting off at each upcoming stop
    alt plan changed (>= 60 s better) / connection slipped / next stop is the action stop / new alert
      S->>A: encrypted Web Push (VAPID)
      A-->>P: lock-screen notification
    end
  end
  P->>S: GET /api/rides/:id (every 10 s while open)
  S-->>P: verdict, timeline stops, map path
```

## How the routing works

1. **Live snapshot.** All 8 GTFS-rt feeds are fetched in parallel, behind a lock so concurrent requests share one download, and cached for 20 s. Each `TripUpdate` becomes `{trip, route, stops: {stop_id: (arr, dep)}}`. Non-passenger timing points (e.g. `R65` in the Montague tunnel) and trips that have already finished are dropped.
2. **Footpaths.** Transfers come from MTA `transfers.txt`: 0 s means same platform, otherwise the published minimum plus a safety margin. User-measured `walk_min` overrides beat MTA values, and MTA values beat the defaults.
3. **RAPTOR.** Round *k* holds the earliest arrival at every platform using exactly *k* trains (up to 3).
   - A global best-arrival label (`tau`) prunes dominated journeys. A journey with more rides must arrive strictly earlier, so "R the wrong way, then back" can't tie the direct R.
   - Boarding is moved to whichever nearby station on the same train lets you leave home latest.
4. **Departure sweep.** RAPTOR is re-run for start times every 3 min across a 45 min horizon (the live-prediction window). The results are filtered to the Pareto set over leave time, arrival time and number of trains.
5. **Ride decisions.** For a train you're on, every upcoming stop after your boarding stop is scored as "get off here, then take the best continuation". The current plan is replaced only if it becomes infeasible or another option is **≥ 60 s faster**. That hysteresis stops alerts flip-flopping on prediction jitter.
6. **Alert relevance.** MTA alerts carry only the line, so direction is parsed from the text ("Coney Island-bound [Q]…") and matched against the terminal of each train in your plan. Alerts are de-duplicated by alert id.

## Project structure

```
server.py              Flask app: feeds, planner, ride watcher, web push, REST endpoints
router.py              RAPTOR router, geocoding and walk matrix, ride decisions, station complexes and boards
accounts.py            Users (Postgres/SQLite), sessions, Google sign-in, rate limiting
config.json            Router parameters, station coordinates, tuned trips
stations.json          496 parent stations {id: [name, lat, lng, lines]} from MTA static GTFS
mta_transfers.json     MTA transfers.txt as {"FROM|TO": seconds}
static/index.html      Entire frontend (UI, ride timeline, MapLibre map, Places type-ahead)
static/sw.js           Service worker: push notifications, offline app shell and network-first API cache
static/manifest.json   PWA manifest
tests/test_simulated.py  Offline tests with simulated feeds and clock
render.yaml, Procfile  Deployment
```

## API overview

All `/api/*` routes except `/api/auth/*` require a signed-in session.

| Method | Route | Purpose |
|---|---|---|
| `GET` | `/api/any/plan?from=&to=` | Door-to-door options between two places (leave-at / arrive-by applied client-side) |
| `GET` | `/api/places/suggest?q=&lat=&lng=&s=` | NYC-restricted place type-ahead (Places Autocomplete) |
| `GET` | `/api/stations/search`, `/api/stations/nearby` | Find stations by name or location |
| `GET` | `/api/stations/<complex>/arrivals` | Live arrivals board for a station complex |
| `GET` | `/api/trains/<trip>/stops?from=` | A train's upcoming stops with transfer lines |
| `POST` | `/api/rides` | Start tracking a train (with a push subscription) |
| `GET` / `DELETE` | `/api/rides/<id>` | Ride state (verdict, timeline, map path) / end ride |
| `GET` | `/api/any/candidates?lat=&lng=` | Trains you might be on right now (*Already on a train?*) |
| `GET` | `/api/alerts` | Current MTA service alerts |
| `PUT` | `/api/me/state`, `/api/me/place/<home or work>` | Sync saved trips and places |
| `POST` | `/api/auth/signup`, `/api/auth/login`, `/api/auth/google/redirect` | Sign in |
| `GET` | `/healthz` | Health check (also reports whether the push key is persistent) |

## Engineering notes

- **Single worker by design.** Ride state lives in memory, so Gunicorn runs one worker with 4 threads. After a restart, the client re-creates its ride with the phone's existing push subscription. This works because the VAPID key is pinned via an environment variable.
- **Free-tier friendly.**
  - Results are cached: geocoding and walk matrices until restart, place suggestions for 10 min, plans for 20 s.
  - API endpoints are rate-limited.
  - A keep-alive ping stops Render's idle sleep while a ride is active.
  - The whole stack runs at $0 for personal use.
- **iOS PWA constraints.**
  - Web Push requires the home-screen app.
  - Google sign-in uses redirect mode, because popups fail in standalone mode.
  - `background-attachment: fixed` is replaced with a fixed pseudo-element.
  - Scroll locking uses `position: fixed` on the body.
  - Gestures are cooperative, so the map doesn't hijack page scroll.
- **Security.**
  - The Google key is server-side only; the client never sees it.
  - Passwords are hashed with scrypt, with a constant-time dummy check so missing accounts can't be detected by timing.
  - Changing a password bumps a session version, which signs out other devices.
  - Google sign-in is protected against CSRF.
  - Startup refuses to run on Render without `DATABASE_URL` and `SECRET_KEY`.

## Running locally

```bash
git clone https://github.com/hrb9339/commute-planner.git && cd commute-planner
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
echo "GOOGLE_MAPS_API_KEY=your_key" > .env         # optional: enables addresses and real walking times
python tests/test_simulated.py                     # offline test suite, no network needed
python server.py                                   # http://localhost:5050
```

The MTA feeds need no API key. Without a Google key, walking times are estimated (distance × 1.3 ÷ 80 m/min) and only *My location* or `lat,lng` inputs work.

## Deploying (Render)

1. **New → Blueprint** on Render and select this repo (it reads `render.yaml`).
2. Set the environment variables:

| Variable | Required | Purpose |
|---|---|---|
| `DATABASE_URL` | yes | Postgres connection string (e.g. Neon free tier) |
| `SECRET_KEY` | yes | Signs session cookies: `python -c "import secrets;print(secrets.token_urlsafe(48))"` |
| `GOOGLE_MAPS_API_KEY` | recommended | Places API (New) + Routes API |
| `VAPID_PRIVATE_KEY` | recommended | Persistent Web Push key (raw 32-byte key, base64url) |
| `GOOGLE_CLIENT_ID` | optional | Enables Google sign-in (OAuth web client) |
| `VAPID_EMAIL` | optional | Contact address for push services |
| `ALLOWED_EMAILS` | optional | Comma-separated emails; makes the deployment private to those accounts (unset = open sign-up) |

3. Optionally, add a cron job that hits `/healthz` every 10 min to keep the free instance awake.
4. On iPhone: open the site in Safari → Share → **Add to Home Screen**, open it from the icon, start a ride and allow notifications.

## Limitations

- Subway only (no buses, PATH or LIRR).
- Live predictions reach about 45 min ahead; later arrive-by times are marked as estimates.
- Many MTA transfer times are a generic 3 min; the config supports measured overrides.

## Data and attribution

Subway data is courtesy of the MTA (GTFS and GTFS-realtime). Route colors follow MTA `routes.txt`; route symbols are drawn in CSS, not taken from MTA artwork. Map data © OpenStreetMap contributors via OpenFreeMap.
