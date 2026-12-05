# Commute planner: Home ↔ NYU Econ, NYU Econ → Jay St

A small web app that reads live MTA predictions for **every subway line**.

- **Accounts:** sign up with email and password, or **Sign in with Google**. You stay signed in until you tap **Sign out** in Settings. Your home and tabs are saved to your account, so they follow you to every device.
- **Your tabs:** **Home** (from wherever you are to the home you set in Settings), **Next trains**, any trips you save, and **+ New**. Tap your avatar for Settings: name, home, password, test notification, sign out.
- **Next trains:** a live arrivals board for any station, like the screens on the platform. **Near me** follows your location and switches to the nearest station when you get to a new one (no notifications, the board just updates). You can also search a station by name (e.g. "atlantic", "36 st r", "w 4") or tap a nearby one. Big stations show all their lines together, with which platform each train uses.
- **Anywhere +:** type any From and To in NYC (address, place name, or **My location**). It searches every line, with up to 2 switches, the same way as your tabs: soonest arrival at the door wins, with no penalty for switching. Tap **Save as tab** to keep a trip next to your others. Hold a tab to rename, edit, delete or drag it.

- **Before you leave:** pick **Leave** (fastest from now, or from a time you set) or **Arrive by** (it tells you when to leave). The main card shows just the answer: "Leave in 10 min", your arrival time, and the trains (e.g. R › N, Switch at 59 St). Tap **Steps** for the walk-by-walk and train-by-train detail. Up to 4 **Other options** sit below as one-line cards; tap one to open it. Each option compares staying on with switching, e.g. R → D at 36 St, and shows "saves X min".
- **Screen:** fills the screen on a phone (one column) and on a laptop (two columns). Service alerts are folded into one line showing the affected lines; tap to read them.
- **On the train:** open **Steps** on the option you took and tap **I'm on this R →**, or tap **Already on a train?** and pick it by its next stop. The ride card follows that train live (refreshes every 15 s) and tells you **Switch at 36 St** or **Stay on the R**, with the connecting train's time and your arrival at work. It also lists the next few connections at each switch point.
- **Live alerts while you ride.** The server re-checks your train and the connecting trains every 15 s, even with your phone locked, and sends a notification when:
  - **the plan changes:** "Change of plan: Stay on the R. The D you were going to catch at 36 St is now leaving 12:02 (was 11:52)." Or the reverse: switch where it wasn't worth it before.
  - **your connection slips 3+ min but is still worth it:** "D at 36 St delayed, still switch."
  - **one stop before you act:** as the train leaves the station before, "Next stop: 36 St. Switch to the D", or "Next stop: 8 St-NYU. Get off" (with the walk and arrival time). At a switch station it mentioned earlier that's no longer worth it: "Next stop: 36 St. Stay on the R."
  - **the MTA posts a new alert** for your lines mid-ride.

  The plan doesn't flip for small changes: another option has to be at least 1 min faster. After you pass the switch station, it assumes you switched and follows your new train. If you didn't switch, tap **Wrong train?**
- Service alerts for the lines on your trips (or, on Next trains and Anywhere, the lines in view). MTA line tokens like `[R]` are drawn as line symbols.
- **Express vs local is automatic:** each train's stops come from the live feed, so it knows when the N makes local stops (weekends, 8 St-NYU) or skips them (weekdays, planned work).

---

## 0. For Claude Code
`CLAUDE.md` has the full handoff notes (architecture, what's verified, what to check first). Offline tests: `python tests/test_simulated.py`.

## 1. Try it on your laptop
```bash
cd commute-planner
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
echo "GOOGLE_MAPS_API_KEY=your_key_here" > .env
python tests/test_simulated.py                         # offline check, no network needed
python server.py
```
Open http://localhost:5050. On your phone on the same Wi-Fi (or your phone's hotspot), use `http://<laptop-ip>:5050`. Location and notifications need HTTPS, so test those on the hosted version.

- **Windows:** works as is. `tzdata` (in requirements) gives Windows the New York time zone, and all data files are read as UTF-8.

- **MTA:** the subway feeds don't need a key.
- **Google:** turn on the **Routes API** (walking times) and the **Places API (New)** (finding addresses for Anywhere; the Geocoding API also works) for your key. Walking times are fetched once per trip and saved. Without a key, the defaults in `config.json` are used.

## 2. Host it for free (Render) to use it on your phone
1. Put the project in a **private** GitHub repo (this one is `hrb9339/commute-planner`). `.env` is git-ignored, so your key won't be uploaded.
2. On https://render.com, go to **New → Blueprint** and pick the repo. It reads `render.yaml`.
3. When asked, fill in the settings:
   - `GOOGLE_MAPS_API_KEY`: your key
   - `DATABASE_URL`: the connection string of a free **Neon** Postgres database (neon.tech → new project → Connection string). Accounts are stored here.
   - `SECRET_KEY`: a long random string (`python -c "import secrets;print(secrets.token_urlsafe(48))"`). It signs the sign-in cookie; changing it signs everyone out.
   - `GOOGLE_CLIENT_ID` (optional): an OAuth **Web application** client ID from Google Cloud → APIs & Services → Credentials. Authorized JavaScript origin: `https://<your-app>.onrender.com`; redirect URI: `https://<your-app>.onrender.com/api/auth/google/redirect`. Without it, the Google button is hidden.
   The app won't start on Render without `DATABASE_URL` and `SECRET_KEY`.
4. Once it's deployed, open `https://<your-app>.onrender.com` on your phone and create an account.
5. **For lock-screen alerts:**
   - **iPhone (iOS 16.4+):** in Safari, tap Share → **Add to Home Screen**, then open the app **from the home-screen icon** (alerts don't work in a Safari tab). Start a ride and tap **Allow** when asked about notifications.
   - **Android (Chrome):** start a ride and tap **Allow**. Adding it to your home screen is optional.
   - To check notifications without riding, tap **Test notification** and lock your phone; a sample alert arrives in ~5 s.
   - The ride card says "Lock-screen alerts on" when it's working. Without notifications, the page still beeps, vibrates (Android) and shows a banner while it's open, and keeps your screen on during the ride.
6. Set `VAPID_PRIVATE_KEY` so notifications keep working after Render restarts the app. Make one with `python -c "import base64;from py_vapid import Vapid01;v=Vapid01();v.generate_keys();print(base64.urlsafe_b64encode(v.private_key.private_numbers().private_value.to_bytes(32,'big')).rstrip(b'=').decode())"`. Optional: `VAPID_EMAIL`, a contact address for push services.
7. Keep it awake: the free tier sleeps after ~15 min idle (the first open then takes 30-50 s). On cron-job.org, add a job that opens `https://<your-app>.onrender.com/healthz` every 10 minutes.

**Free-tier note:** Render puts free apps to sleep after about 15 minutes without visits. The first load after that takes about 30–60 seconds, so open it at home a few minutes before you leave. During a ride, the server visits itself every 4 minutes so it stays awake, even with your phone locked. If the server restarts mid-ride, the page re-attaches to your train the next time it's opened, but lock-screen alerts stop until you start the ride again. Railway, Fly.io or PythonAnywhere work too: the start command is in `Procfile`.

**Restricting your Google key:** in Google Cloud → Credentials, limit the key to the Routes API only.

## 3. How it decides
- **Door to door:** walk to the station (Google) + street-to-platform (`entry_min`) + train time (live) + platform-to-street (`exit_min`) + walk to the destination (Google).
- **Switches:** at each switch point, it takes your train's live arrival time there. It then looks at the other trains leaving that platform at least `transfer_gap_min` later, and picks whichever gets you to work soonest. A switch is only suggested if it beats staying on.
- **"Worth it if the other train leaves by 8:29":** the latest departure at that stop that still beats staying on, using the typical run time of the connecting line right now.
- **Ties:** if switching at 36 St and at Atlantic gets you in at the same time, it says 36 St. Once you're on the faster train, it can't leave without you.
- **Time limits:** live predictions cover about the next 30–60 minutes. For an Arrive-by time further ahead (e.g. tomorrow 9:30), the main card shows one *estimate* from the typical door-to-door time; check again about 30 min before you leave.
- **Live-feed cleanup:** non-passenger timing points in the tunnels (e.g. `R65`) and trains that already finished their run are ignored.

## 4. Which switches it considers
| Trip | Switch point | Walk between platforms |
|---|---|---|
| To NYU Econ | 59 St, 36 St, Atlantic (R ↔ D/N) | same platform |
| | DeKalb Av (R → B/Q) | 3 min (MTA generic value) |
| | Jay St-MetroTech (R → A/C/F) | 1.5 min (MTA) |
| | Atlantic Av (R → B/Q platform) | 5 min (MTA) |
| To Home | same stations in reverse, ending on the R (only the R stops at Bay Ridge Av) | |

Walking times come from the MTA's published transfer table (`mta_transfers.json`, from their subway GTFS). Many entries are a flat 3 minutes, so they're planning values, not measurements. **Time each switch once yourself** (from stepping off the train to standing on the other platform) and set `"walk_min": <minutes>` on that transfer in `config.json`. Your value always wins. The settings panel shows which source each switch is using.

A walking switch is only suggested if the connecting train leaves at least **walk + `walk_margin_min`** (default 1 min) after you arrive. Each option shows "1.5 min walk · 3 min spare" so you can judge for yourself.

## 5. How Anywhere works
1. It finds your From/To with Google, then the subway stations within ~1.2 km of each (up to 8), with Google walking times.
2. It runs a standard transit-routing search (RAPTOR) over the live predictions from all 8 MTA feeds. Round 1 is the best with one train, round 2 with one switch, round 3 with two switches.
3. Switches use the MTA's published transfer times (`mta_transfers.json`): 0 for same-platform, otherwise their time + 1 min margin. Switching at a station where the MTA lists no time is assumed to take 2 min.
4. It repeats the search for departures every 3 min over the next 45 min (the live-data window) and keeps the options that aren't beaten on leaving later, arriving earlier, and fewer switches.
5. **On the train:** it checks every upcoming stop ("if I get off here, what's the best I can do from there?") and recommends the best one. You get the same alerts as your tabs: change of plan, delay, a "Next stop: … Get off" alert one stop before, and MTA alerts.

**Next trains notes:** underground, your phone's location may lag until it gets Wi-Fi or a cell signal at the station. Times are the MTA's live predictions, the same data as the station countdown clocks. Trains that end at that station are left out, since you can't board them.

Limits: subway only (no buses, ferries, PATH or LIRR). Station entry/exit is a generic 1.5 min unless set in `anywhere.station_access_overrides`. Live data only reaches ~45 min ahead.

## 6. Tuning (`config.json`)
- `entry_min` / `exit_min` per station: street ↔ platform minutes. The D platforms at W 4 St and Broadway-Lafayette are deeper.
- `transfer_gap_min`: the shortest switch it will suggest (default 0.5 min). Raise it to 1–1.5 if you'd rather not risk tight ones. `tight_transfer_sec` controls the "tight" warning.
- `arrival_buffer_min`: slack before your Arrive-by time.
- `places.jay`: change it if you're going to a specific building near Jay St (e.g. 6 MetroTech).
- **New trip:** copy a block in `trips` and list its start stations (with lines to board), switch points and end stations. Add any new station coordinates to `stations`. Stop IDs come from MTA's GTFS `stops.txt` and end in `N`/`S` for direction.
