"""
Offline tests with a simulated MTA feed (no network needed).
Run from the project folder:   python tests/test_simulated.py

They patch `requests.get` (MTA feeds + alerts), the clock, and web push, then check:
  1. Home -> Work: R -> D at 36 St is suggested when the D comes soon
  2. Ride mode: a D delay flips the plan to "stay on the R" and sends push alerts
  3. Walking transfers: with the D badly late, R -> F at Jay St / R -> B at DeKalb are found
  4. Anywhere: router finds R -> D at 36 St between two coordinates
  5. Next trains: station board groups the Atlantic Av complex and labels platforms
  6. Accounts: sign-up, sign-in, sign-in gate, saved tabs/home, password change, rate limits
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import tempfile  # noqa: E402
TMPDB = os.path.join(tempfile.mkdtemp(), "test.db")
os.environ["DATABASE_URL"] = "sqlite:///" + TMPDB  # a throwaway database, never your real one
os.environ.pop("RENDER", None)

from google.transit import gtfs_realtime_pb2 as pb  # noqa: E402
import pywebpush  # noqa: E402
import server  # noqa: E402
import router  # noqa: E402

T0 = int(time.time())
CLOCK = [T0]
server.time.time = lambda: CLOCK[0]
router.time.time = lambda: CLOCK[0]
m = lambda x: T0 + int(x * 60)

PUSHES = []
pywebpush.webpush = lambda **kw: PUSHES.append(json.loads(kw["data"]))


def trip(tid, route, start, seq):
    out, t = [], start
    for sid, gap in seq:
        t += gap
        out.append((sid, m(t)))
    return [tid, route, out]


R_N = [("R42N", 0), ("R41N", 2), ("R40N", 1.5), ("R39N", 1.5), ("R36N", 2.5), ("R35N", 2), ("R34N", 1.5),
       ("R33N", 1.5), ("R32N", 1.5), ("R31N", 2.5), ("R30N", 1.5), ("R29N", 1.5), ("R28N", 2), ("R27N", 4),
       ("R26N", 1.5), ("R25N", 1.5), ("R24N", 1.5), ("R23N", 2), ("R22N", 2), ("R21N", 1.5)]
D_N = [("R36N", 0), ("R31N", 6), ("D22N", 11), ("D21N", 3), ("D20N", 2)]
F_N = [("A41N", 0), ("F18N", 2), ("F16N", 2.5), ("F15N", 1.5), ("F14N", 1.5), ("D21N", 1.5), ("D20N", 2)]

FEEDS = {}
ALERTS = {"entity": []}


def reset_feeds():
    FEEDS.clear()
    FEEDS["nqrw"] = [trip(f"R{i}", "R", b, R_N) for i, b in enumerate((6, 14, 22, 30))]
    FEEDS["bdfm"] = [trip("D0", "D", 13, D_N), trip("D1", "D", 23, D_N), trip("D2", "D", 33, D_N)]
    FEEDS["ace"] = []
    FEEDS["other"] = []


def encode(trips):
    msg = pb.FeedMessage()
    msg.header.gtfs_realtime_version = "1.0"
    msg.header.timestamp = CLOCK[0]
    for tid, route, stops in trips:
        e = msg.entity.add(); e.id = tid
        tu = e.trip_update; tu.trip.trip_id = tid; tu.trip.route_id = route
        for sid, t in stops:
            if t + 20 >= CLOCK[0] - 30:  # real feeds drop stops already passed
                s = tu.stop_time_update.add(); s.stop_id = sid; s.arrival.time = t; s.departure.time = t + 20
    return msg.SerializeToString()


class Resp:
    def __init__(self, content=b"", j=None):
        self.content, self._j, self.ok, self.status_code = content, j, True, 200

    def raise_for_status(self):
        pass

    def json(self):
        return self._j


def fake_get(url, timeout=0, **kw):
    if "alerts" in url:
        return Resp(j=ALERTS)
    for key in ("nqrw", "bdfm", "ace"):
        if url.endswith("gtfs-" + key):
            return Resp(encode(FEEDS[key]))
    return Resp(encode(FEEDS["other"]))


server.requests.get = fake_get


def refresh():
    server._cache["t"] = 0
    server._alert_cache["t"] = 0
    server._any_cache.clear()
    for r in server.RIDES.values():
        r["t"] = 0


def check(cond, msg):
    print(("PASS  " if cond else "FAIL  ") + msg)
    if not cond:
        global FAILED
        FAILED += 1


FAILED = 0
# the tests move a fake clock back and forth; a login cookie re-signed "in the future" would look forged
server.app.config["SESSION_REFRESH_EACH_REQUEST"] = False
c = server.app.test_client()
check(c.get("/api/trips").status_code == 401, "API needs sign-in")
r = c.post("/api/auth/signup", json={"email": "Tester@Example.com", "password": "correct horse", "name": "Tess"})
check(r.status_code == 200 and r.json["user"]["email"] == "tester@example.com", f"Sign up ({r.status_code} {r.json})")

# 1. Planner suggests the D switch
reset_feeds(); refresh()
plan = c.get("/api/plan?trip=to_work").json
labels = [o["label"] for o in plan["options"] if not o["estimated"]]
check(any("D at 36 St" in l for l in labels), f"Home→Work offers R → D at 36 St ({labels[:3]})")

# 2. Ride: D delay flips plan to stay, with pushes
CLOCK[0] = m(16); refresh(); PUSHES.clear()
r = c.post("/api/rides", json={"trip": "to_work", "train": "R1", "sub": {"endpoint": "x", "keys": {}}}).json
check(r["plan"]["kind"] == "switch", f"Ride starts with switch plan ({r['plan'].get('label') or r['plan']['text']})")
FEEDS["bdfm"][1] = trip("D1", "D", 33, D_N)  # D1 now 10 min late
CLOCK[0] = m(17); refresh()
r = c.get(f"/api/rides/{r['id']}").json
check(r["plan"]["kind"] in ("stay", "switch") and any("Change of plan" in p["title"] for p in PUSHES),
      f"D delay sends 'Change of plan' push ({[p['title'] for p in PUSHES]})")

# 3. Walking transfers found when D is very late
reset_feeds()
FEEDS["bdfm"] = [trip("D9", "D", 40, D_N), trip("F1", "F", 36, F_N)]
CLOCK[0] = m(16); refresh()
snap = server.ride("to_work", "R1")
names = [o.get("at") for o in [snap["best"]] if o]
check(snap["best"] and snap["best"]["kind"] == "switch" and "Jay St" in snap["best"]["at"],
      f"Walking transfer R → F at Jay St chosen when D is late ({names})")

# 4. Anywhere router
reset_feeds(); CLOCK[0] = T0; refresh()
j = c.get("/api/any/plan?from=40.63389,-74.02165&to=40.73098,-73.99605").json
check(any("D" in o["label"] for o in j["options"]), f"Anywhere finds a D route ({[o['label'] for o in j['options']][:3]})")

# 5. Station board
FEEDS["nqrw"].append(trip("Q1", "Q", 5, [("D24N", 0), ("R30N", 2), ("Q01N", 8)]))
refresh()
cid = router.COMPLEX_OF["R31"]
b = c.get(f"/api/stations/{cid}/arrivals").json
plats = {t["platform"] for d in b["dirs"] for t in d["trains"]}
check(b["station"]["name"].startswith("Atlantic") and len(b["station"]["line_list"]) >= 9,
      f"Atlantic Av complex groups lines {b['station']['line_list']}")
check(any("B Q" in (p or "") for p in plats), f"Platforms labelled ({plats})")
q = next(t for d in b["dirs"] for t in d["trains"] if t["trip"] == "Q1")
u = c.get(f"/api/trains/{q['trip']}/stops?from={cid}").json
check([s["name"] for s in u.get("stops", [])][:1] == ["DeKalb Av"] and "Q" not in u["stops"][0]["lines"]
      and "R" in u["stops"][0]["lines"] and u["from"].startswith("Atlantic"),
      f"Train's upcoming stops, with lines to switch to ({u.get('stops', [])[:1]})")
check(c.get(f"/api/trains/nope/stops?from={cid}").status_code == 404, "Unknown train: 404")

# 8. "Next stop" alerts: one stop before the switch, then one stop before getting off
reset_feeds(); CLOCK[0] = m(16); refresh(); PUSHES.clear()
rid = c.post("/api/rides", json={"trip": "to_work", "train": "R1", "sub": {"endpoint": "x", "keys": {}}}).json["id"]
CLOCK[0] = m(18); refresh(); c.get(f"/api/rides/{rid}")      # next stop is 45 St: nothing to do there yet
early = [p["title"] for p in PUSHES]
CLOCK[0] = m(20); refresh(); c.get(f"/api/rides/{rid}")      # left 45 St, next stop 36 St
check(not any(t.startswith("Next stop") for t in early) and
      any(p["title"] == "Next stop: 36 St. Switch to the D" for p in PUSHES),
      f"Alert one stop before the switch ({[p['title'] for p in PUSHES]})")
CLOCK[0] = m(41); refresh(); c.get(f"/api/rides/{rid}")      # on the D, left Grand St
check(any(p["title"] == "Next stop: Broadway-Lafayette. Get off" for p in PUSHES),
      f"Alert one stop before getting off ({[p['title'] for p in PUSHES][-2:]})")
n = len(PUSHES); refresh(); c.get(f"/api/rides/{rid}")
check(len(PUSHES) == n, "Each next-stop alert is sent only once")

# 7. Live-feed quirks: timing points (not stations) are dropped; alert text is cleaned for push
parsed, _ = server.parse_feed(encode([trip("RT", "R", 60, [("R28N", 0), ("R65N", 2), ("R27N", 2)])]))
check(list(parsed[0]["stops"]) == ["R28N", "R27N"], f"Timing point R65N dropped ({list(parsed[0]['stops'])})")
check(server.plain_alert("Expect [2][4]  delays.\nUse [R]") == "Expect 2 4 delays. Use R", "Alert text cleaned for push")

# 9. Anywhere boards at the nearest station that works, never "R the wrong way, then R back"
#    (bug seen live: Bay Ridge -> Jay St said walk to Bay Ridge Av, R south to 77 St, R north)
reset_feeds()
R_N_FULL = [("R45N", 0), ("R44N", 2), ("R43N", 2), ("R42N", 2)] + R_N[1:]
R_S = [("R41S", 0), ("R42S", 2), ("R43S", 1.5), ("R44S", 2), ("R45S", 2)]
FEEDS["nqrw"] = [trip("RN1", "R", 12, R_N_FULL), trip("RN2", "R", 24, R_N_FULL),
                 trip("RS1", "R", 6, R_S), trip("RS2", "R", 16, R_S)]
FEEDS["bdfm"] = []
CLOCK[0] = T0; refresh()
j = c.get("/api/any/plan?from=40.63389,-74.02165&to=40.692338,-73.987342").json
starts = [(o["legs"][0]["from"], o["rides"]) for o in j["options"]]
check(starts and all(s.startswith("Bay Ridge") and n == 1 for s, n in starts),
      f"Home→Jay St: R direct from Bay Ridge Av only ({starts})")

# 6. Accounts
c2 = server.app.test_client()
check(c2.get("/").status_code == 200 and c2.get("/api/me").status_code == 401, "Page opens signed out; API doesn't")
check(c2.post("/api/auth/signup", json={"email": "tester@example.com", "password": "another pass"}).status_code == 409,
      "Same email can't sign up twice")
check(c2.post("/api/auth/signup", json={"email": "x@y.co", "password": "short"}).status_code == 400, "Short password refused")
check(c2.post("/api/auth/login", json={"email": "tester@example.com", "password": "wrong pass!"}).status_code == 401,
      "Wrong password refused")
r = c2.post("/api/auth/login", json={"email": " TESTER@example.com", "password": "correct horse"})
check(r.status_code == 200 and c2.get("/api/me").status_code == 200, "Sign in (email case/space ignored)")
st = {"tabs": [{"id": "abc1", "name": "Gym", "from": "My location", "to": "Barclays Center"},
               {"id": "BAD ID!", "name": "x", "from": "a", "to": "b"}],
      "prefs": {"order": ["stations", "home", "bm:abc1"], "names": {"home": "Casa"}}}
c2.put("/api/me/state", json=st)
me = c.get("/api/me").json  # the other device sees it
check([x["name"] for x in me["state"]["tabs"]] == ["Gym"] and me["state"]["prefs"]["names"] == {"home": "Casa"},
      f"Tabs + tab settings saved per account, bad ids dropped ({me['state']})")
r = c2.put("/api/me/home", json={"text": "40.63389,-74.02165"})
check(r.status_code == 200 and abs(c.get("/api/me").json["user"]["home"]["lat"] - 40.63389) < 1e-6, "Home saved")
r = c2.put("/api/me/home", json={"lat": 40.6339012, "lng": -74.0216488})
h = r.json.get("home") or {}
check(r.status_code == 200 and h.get("pinned") and h["text"] == "40.6339,-74.02165" and h["name"],
      f"Home from current location: exact point kept, named ({h})")
check(c2.put("/api/me/home", json={"lat": 51.5, "lng": -0.12}).status_code == 400, "Home outside NYC refused")
r = c2.put("/api/me/place/work", json={"text": "40.73098,-73.99605"})
check(r.status_code == 200 and c2.get("/api/me").json["user"]["work"]["lat"] == 40.73098, "Work saved in your profile")
check(c2.put("/api/me/place/gym", json={"text": "x"}).status_code == 404, "Only home and work are places")
check(router.geocode("40.73098,-73.99605|Work", "")["name"] == "Work", "Saved place keeps its name in routes")
r = c2.put("/api/me/home", json={"text": "40.63389,-74.02165"})
check(c2.post("/api/me/password", json={"current": "nope nope", "new": "brand new pass"}).status_code == 400,
      "Password change needs the current password")
r = c2.post("/api/me/password", json={"current": "correct horse", "new": "brand new pass"})
check(r.status_code == 200 and c2.get("/api/me").status_code == 200 and c.get("/api/me").status_code == 401,
      "Password change keeps this device signed in, signs out the others")
check(c.post("/api/auth/login", json={"email": "tester@example.com", "password": "brand new pass"}).status_code == 200,
      "New password works")
c3 = server.app.test_client()
codes = [c3.post("/api/auth/login", json={"email": "nobody@example.com", "password": "guess guess"}).status_code
         for _ in range(12)]
check(codes[-1] == 429, f"Repeated wrong sign-ins get rate limited ({codes[-3:]})")
rid = c.post("/api/rides", json={"kind": "any", "train": "R1", "dst": {"lat": 40.73, "lng": -73.99}}).json["id"]
check(c3.get(f"/api/rides/{rid}").status_code == 401 and c.get(f"/api/rides/{rid}").status_code == 200,
      "Rides are private to the user who started them")
c2.post("/api/auth/logout")
check(c2.get("/api/me").status_code == 401, "Sign out")
c4 = server.app.test_client()
c4.post("/api/auth/signup", json={"email": "gone@example.com", "password": "delete me 123"})
check(c4.post("/api/me/delete", json={"password": "nope nope"}).status_code == 400 and c4.get("/api/me").status_code == 200,
      "Delete account needs the right password")
r = c4.post("/api/me/delete", json={"password": "delete me 123"})
check(r.status_code == 200 and c4.get("/api/me").status_code == 401
      and c4.post("/api/auth/login", json={"email": "gone@example.com", "password": "delete me 123"}).status_code == 401,
      "Delete account removes it and signs out")

# Ride started before boarding (train still at its terminal): stops before where you get on aren't choices
CLOCK[0] = m(10); reset_feeds(); refresh()
r = c.post("/api/rides", json={"kind": "any", "train": "R1", "board": "R36N", "dst": {"lat": 40.73, "lng": -73.99}}).json
seq = [x["id"] for x in r["train"]["stops"]]
early = set(seq[:seq.index("R36N") + 1])
check(r.get("board", {}).get("id") == "R36N" and bool(r["options"]) and all(o["alight"] not in early for o in r["options"])
      and seq[0] == "R42N" and bool(r["train"]["stops"][0]["lat"]), "Ride before boarding ignores stops before where you get on")

# MTA alerts: only your plan's trains, in your direction
q_south = {"id": "a1", "routes": ["Q"], "text": "Coney Island-Stillwell Av-bound [Q] trains are running with delays."}
check(not server.alert_applies(q_south, [("N", "Astoria-Ditmars Blvd")]), "Alert on another line isn't sent")
check(not server.alert_applies(q_south, [("Q", "96 St")]), "Alert for the other direction isn't sent")
check(server.alert_applies(q_south, [("Q", "Coney Island-Stillwell Av")]), "Alert for your direction is sent")
short = {"id": "a3", "routes": ["N"], "text": "Coney Island-bound [N] trains are delayed."}
check(not server.alert_applies(short, [("N", "Astoria-Ditmars Blvd")]) and server.alert_applies(short, [("N", "Coney Island-Stillwell Av")]),
      "Short direction names work (Coney Island-bound)")
check(server.alert_applies({"id": "a2", "routes": ["Q"], "text": "[Q] trains are delayed."}, [("Q", "96 St")]),
      "Alert with no direction is sent")

# One ride per person: starting again replaces the old ride, so alerts go out once
first = c.post("/api/rides", json={"kind": "any", "train": "R1", "dst": {"lat": 40.73, "lng": -73.99}}).json["id"]
second = c.post("/api/rides", json={"kind": "any", "train": "R2", "dst": {"lat": 40.73, "lng": -73.99}}).json["id"]
check(c.get(f"/api/rides/{first}").status_code == 404 and c.get(f"/api/rides/{second}").status_code == 200,
      "A new ride replaces your old one")
ALERTS["entity"] = [{"id": "x1", "alert": {"informed_entity": [{"route_id": "R"}],
                     "header_text": {"translation": [{"language": "en", "text": "[R] trains are delayed."}]}}}]
n = len(PUSHES)
for k in server.RIDES.values():
    k["sub"] = {"endpoint": "x", "keys": {}}
refresh(); c.get(f"/api/rides/{second}"); refresh(); c.get(f"/api/rides/{second}")
check(sum("MTA alert" in p["title"] for p in PUSHES[n:]) == 1, "An alert is sent once")
ALERTS["entity"] = []

# Place suggestions: signed-in only, empty for too-short input, never an error
check(c3.get("/api/places/suggest?q=jay").status_code == 401 and c.get("/api/places/suggest?q=j").json == [],
      "Place suggestions need sign-in and 2+ letters")

# Private mode: ALLOWED_EMAILS limits sign-up, sign-in and existing sessions to those emails
import os
os.environ["ALLOWED_EMAILS"] = "tester@example.com"
c5 = server.app.test_client()
check(c5.post("/api/auth/signup", json={"email": "new@example.com", "password": "long enough 1"}).status_code == 403
      and c5.post("/api/auth/login", json={"email": "new@example.com", "password": "long enough 1"}).status_code == 403,
      "Private mode: other emails can't sign up or sign in")
check(c.get("/api/me").status_code == 200, "Private mode: the allowed account keeps working")
os.environ["ALLOWED_EMAILS"] = "someone-else@example.com"
check(c.get("/api/me").status_code == 401, "Private mode: a session for an email not on the list ends")
del os.environ["ALLOWED_EMAILS"]

print("\nAll passed." if not FAILED else f"\n{FAILED} failed.")
sys.exit(1 if FAILED else 0)
