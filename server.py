"""
Commute planner: door-to-door NYC subway trips on live MTA predictions, with no transfer penalty,
"next stop" alerts while you ride, and user accounts (each user's home and saved trips).

Run:  python server.py     then open http://localhost:5050
"""
import json
import os
import time
import threading
from pathlib import Path

import requests
import router
from flask import Flask, jsonify, send_from_directory, request
from google.transit import gtfs_realtime_pb2

BASE = Path(__file__).parent
CONFIG = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
TRIPS = {t["id"]: t for t in CONFIG["trips"]}
S_ANY = router.Settings(CONFIG)
WALK_CACHE = BASE / "walk_cache.json"

_MTA = "https://api-endpoint.mta.info/Dataservice/mtagtfsfeeds/nyct%2F"
FEEDS = {name: _MTA + path for name, path in {
    "1234567S": "gtfs", "ace": "gtfs-ace", "bdfm": "gtfs-bdfm", "g": "gtfs-g",
    "jz": "gtfs-jz", "l": "gtfs-l", "nqrw": "gtfs-nqrw", "sir": "gtfs-si"}.items()}
ALERTS_URL = "https://api-endpoint.mta.info/Dataservice/mtagtfsfeeds/camsys%2Fsubway-alerts.json"
FEED_TTL = 20  # seconds


def load_env():
    env = BASE / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()
GOOGLE_KEY = os.environ.get("GOOGLE_MAPS_API_KEY", "")
import accounts  # noqa: E402  (after load_env: it reads DATABASE_URL / SECRET_KEY)


STOP_NAMES = json.loads((BASE / "stop_names.json").read_text(encoding="utf-8"))


def station(stop_id):
    # stop ids are station id + N/S direction letter
    return CONFIG["stations"][stop_id[:-1]]


def stop_name(stop_id):
    base = stop_id[:-1] if stop_id[-1] in "NS" else stop_id
    return CONFIG["stations"].get(base, {}).get("name") or STOP_NAMES.get(base, stop_id)


# --------------------------------------------------------------------------- live feed

_cache = {"t": 0, "trips": [], "feed_ts": 0, "errors": []}
_lock = threading.Lock()


def parse_feed(raw):
    """-> list of {id, route, stops: {stop_id: (arr, dep)}}, header timestamp."""
    msg = gtfs_realtime_pb2.FeedMessage()
    msg.ParseFromString(raw)
    out = []
    for ent in msg.entity:
        if not ent.HasField("trip_update"):
            continue
        tu = ent.trip_update
        stops = {}
        for s in tu.stop_time_update:
            # Live feeds include non-passenger timing points (e.g. R65 in the Montague tunnel, R60 in the
            # 60 St tunnel). They aren't stations: nobody can get off there, so drop them.
            if router.parent(s.stop_id) not in router.STATIONS:
                continue
            arr = s.arrival.time if s.HasField("arrival") and s.arrival.time else 0
            dep = s.departure.time if s.HasField("departure") and s.departure.time else 0
            arr, dep = arr or dep, dep or arr  # first/last stops carry only one of the two times
            if arr:
                stops[s.stop_id] = (arr, dep)
        if stops:
            out.append({"id": tu.trip.trip_id, "route": tu.trip.route_id, "stops": stops})
    return out, msg.header.timestamp


def get_trips():
    # fetch while holding the lock so concurrent requests share one download
    with _lock:
        if time.time() - _cache["t"] < FEED_TTL:
            return _cache
        trips, errors, ts = [], [], 0

        def fetch(item):
            name, url = item
            try:
                r = requests.get(url, timeout=10)
                r.raise_for_status()
                return parse_feed(r.content) + (None,)
            except Exception as e:
                return [], 0, f"{name} feed: {e}"

        from concurrent.futures import ThreadPoolExecutor
        stale = time.time() - 300  # feeds keep some finished trips around for hours
        with ThreadPoolExecutor(len(FEEDS)) as ex:
            for t, h, err in ex.map(fetch, FEEDS.items()):
                trips += [x for x in t if max(a for a, d in x["stops"].values()) >= stale]
                ts = max(ts, h)
                if err:
                    errors.append(err)
        _cache.update(t=time.time(), trips=trips, feed_ts=ts, errors=errors)
        return _cache


# --------------------------------------------------------------------------- walking times

def _defaults(tc):
    d = {f"start:{s}": v["walk_min_default"] for s, v in tc["starts"].items()}
    d.update({f"end:{s}": v["walk_min_default"] for s, v in tc["ends"].items()})
    return d


def walk_times(tc):
    """Minutes, keyed 'start:<stop>' (origin -> station) and 'end:<stop>' (station -> destination)."""
    defaults = _defaults(tc)
    # ask Google again only if the addresses or stations for this trip change
    sig = json.dumps([CONFIG["places"][tc["from"]], CONFIG["places"][tc["to"]],
                      sorted(tc["starts"]), sorted(tc["ends"])])
    cache = json.loads(WALK_CACHE.read_text(encoding="utf-8")) if WALK_CACHE.exists() else {}
    c = cache.get(tc["id"])
    if c and c.get("sig") == sig:
        return {**defaults, **c["walk"]}, c["source"]
    if not GOOGLE_KEY:
        return defaults, "defaults (no Google key)"
    try:
        walk = google_walks(tc)
        cache[tc["id"]] = {"sig": sig, "walk": walk, "source": "Google Maps"}
        WALK_CACHE.write_text(json.dumps(cache, indent=2), encoding="utf-8")
        return {**defaults, **walk}, "Google Maps"
    except Exception as e:
        return defaults, f"defaults (Google error: {e})"


def google_walks(tc):
    starts, ends = list(tc["starts"]), list(tc["ends"])
    ll = lambda sid: {"waypoint": {"location": {"latLng": {"latitude": station(sid)["lat"],
                                                            "longitude": station(sid)["lng"]}}}}
    # one matrix call covers both legs: origin 0 -> start stations, end stations -> destination
    origins = [{"waypoint": {"address": CONFIG["places"][tc["from"]]}}] + [ll(s) for s in ends]
    dests = [ll(s) for s in starts] + [{"waypoint": {"address": CONFIG["places"][tc["to"]]}}]
    r = requests.post(
        "https://routes.googleapis.com/distanceMatrix/v2:computeRouteMatrix",
        headers={"X-Goog-Api-Key": GOOGLE_KEY,
                 "X-Goog-FieldMask": "originIndex,destinationIndex,duration,condition"},
        json={"origins": origins, "destinations": dests, "travelMode": "WALK"},
        timeout=15,
    )
    r.raise_for_status()
    out = {}
    for el in r.json():
        if el.get("condition") != "ROUTE_EXISTS":
            continue
        oi, di = el["originIndex"], el["destinationIndex"]
        mins = round(int(el["duration"].rstrip("s")) / 60, 1)
        if oi == 0 and di < len(starts):
            out[f"start:{starts[di]}"] = mins
        elif oi > 0 and di == len(starts):
            out[f"end:{ends[oi - 1]}"] = mins
    if not out:
        raise RuntimeError("no walking routes returned (is the Routes API enabled?)")
    return out


# --------------------------------------------------------------------------- planner

def best_end(tc, trip, after_time, walk):
    """Best station to get off this train -> (door_time, stop_id, train_arrival) or None."""
    best = None
    for sid, e in tc["ends"].items():
        if sid in trip["stops"]:
            arr = trip["stops"][sid][0]
            if arr > after_time:
                door = arr + (e["exit_min"] + walk[f"end:{sid}"]) * 60
                if best is None or door < best[0]:
                    best = (door, sid, arr)
    return best


def leg(route, from_stop, dep, to_stop, arr):
    return {"route": route, "from": stop_name(from_stop), "dep": dep, "to": stop_name(to_stop), "arr": arr}


# --------------------------------------------------------------------------- transfers
# A transfer = get off at one of `from` stops, (walk), board at one of `to` stops.
# Same-platform transfers have walk 0. Walk time: your own timing (walk_min in config) >
# MTA's published minimum transfer time (mta_transfers.json) > default_walk_transfer_min.

MTA_TRANSFERS = json.loads((BASE / "mta_transfers.json").read_text(encoding="utf-8"))


def prepare_transfer(x):
    frm = x.get("from") or [x["stop"]]
    to = x.get("to") or [x["stop"]]
    key = f"{frm[0][:-1]}|{to[0][:-1]}"
    if x.get("walk_min") is not None:
        w, src = x["walk_min"] * 60, "your timing"
    elif key in MTA_TRANSFERS:
        w, src = MTA_TRANSFERS[key], "MTA published"
    else:
        w, src = CONFIG["default_walk_transfer_min"] * 60, "default guess"
    same = w == 0
    need = CONFIG["transfer_gap_min"] * 60 if same else w + CONFIG["walk_margin_min"] * 60
    x.update({"from_": frm, "to_": to, "walk_sec": w, "same_platform": same,
              "need_sec": need, "walk_source": src})


for _tc in CONFIG["trips"]:
    for _x in _tc["transfers"]:
        prepare_transfer(_x)


def walk_note(x):
    return "" if x["same_platform"] else f" ({x['walk_sec'] / 60:g} min walk)"


def transfer_arrival(train, x, after):
    """(stop, time) where this train reaches transfer x after `after`, or None."""
    for fs in x["from_"]:
        if fs in train["stops"] and train["stops"][fs][0] > after:
            return fs, train["stops"][fs][0]
    return None


def connections(tc, train, x, x_arr, trips, walk, n=3):
    """Trains you could catch at transfer x if your train gets there at x_arr (soonest first)."""
    tight = CONFIG["tight_transfer_sec"]
    found = []
    for u in trips:
        # switching to a later train on the same line never helps
        if u["id"] == train["id"] or u["route"] == train["route"] or u["route"] not in tc["routes"]:
            continue
        ts = next((s for s in x["to_"] if s in u["stops"]), None)
        if not ts:
            continue
        dep = u["stops"][ts][1]
        if dep < x_arr + x["need_sec"]:
            continue
        found.append((dep, u, ts))
    found.sort(key=lambda f: f[0])
    out = []
    for dep, u, ts in found:
        e = best_end(tc, u, dep, walk)
        if e:
            spare = dep - x_arr - x["walk_sec"]  # slack left after walking to the platform
            out.append({"trip": u["id"], "route": u["route"], "board_stop": ts, "dep": dep,
                        "wait_sec": dep - x_arr, "spare_sec": spare, "walk_sec": x["walk_sec"],
                        "tight": spare < tight, "door": e[0], "end": station(e[1])["name"],
                        "end_stop": e[1], "end_arr": e[2]})
        if len(out) >= n:
            break
    return out


def jump_rule(tc, x, first_route, stay_door, trips, walk):
    """Latest connecting departure at transfer x that still beats staying on."""
    runs = []
    for t in trips:
        if t["route"] == first_route or t["route"] not in tc["routes"]:
            continue
        ts = next((s for s in x["to_"] if s in t["stops"]), None)
        if ts:
            dep = t["stops"][ts][1]
            e = best_end(tc, t, dep, walk)
            if e:
                runs.append(e[0] - dep)
    if not runs:
        return None
    runs.sort()
    return stay_door - runs[len(runs) // 2]


def itineraries(tc, trips, walk, now):
    out = []
    for sid, st in tc["starts"].items():
        lead = (walk[f"start:{sid}"] + st["entry_min"]) * 60
        first = [t for t in trips if t["route"] in st["routes"] and sid in t["stops"]
                 and t["stops"][sid][1] >= now + 30]
        first.sort(key=lambda t: t["stops"][sid][1])
        for t in first[:10]:
            board = t["stops"][sid][1]
            base = {"start": station(sid)["name"], "walk_to_start": walk[f"start:{sid}"],
                    "train_id": t["id"], "train_route": t["route"],
                    "board": board, "leave_by": board - lead, "estimated": False}
            direct = best_end(tc, t, board, walk)
            if direct:
                out.append({**base, "door": direct[0],
                            "label": f"{t['route']} to {station(direct[1])['name']}",
                            "legs": [leg(t["route"], sid, board, direct[1], direct[2])]})
            for x in tc["transfers"]:
                hit = transfer_arrival(t, x, board)
                if not hit:
                    continue
                fs, x_arr = hit
                conns = connections(tc, t, x, x_arr, trips, walk, n=6)
                if not conns:
                    continue
                c = min(conns, key=lambda c: c["door"])
                if direct and c["door"] >= direct[0]:
                    continue  # not faster than staying on
                it = {**base, "door": c["door"],
                      "label": f"{t['route']} → {c['route']} at {x['name']}{walk_note(x)} → {c['end']}",
                      "transfer_at": x["name"], "wait_sec": c["wait_sec"], "walk_sec": x["walk_sec"],
                      "spare_sec": c["spare_sec"], "tight": c["tight"],
                      "legs": [leg(t["route"], sid, board, fs, x_arr),
                               leg(c["route"], c["board_stop"], c["dep"], c["end_stop"], c["end_arr"])]}
                if direct:
                    it["stay_door"] = direct[0]
                    it["stay_label"] = f"stay on {t['route']}"
                    jr = jump_rule(tc, x, t["route"], direct[0], trips, walk)
                    if jr:
                        it["jump_by"] = jr
                out.append(it)
    return out


def pareto(its, now):
    """Keep only options where nothing else lets you leave later AND arrive no later."""
    its = [i for i in its if i["leave_by"] >= now - 180]
    its.sort(key=lambda i: (-i["leave_by"], i["door"]))
    keep, best_door = [], float("inf")
    for i in its:
        if i["door"] < best_door:
            keep.append(i)
            best_door = i["door"]
    keep.reverse()
    return keep


def build_plan(trip_id):
    tc = TRIPS[trip_id]
    feed = get_trips()
    walk, walk_src = walk_times(tc)
    now = time.time()
    opts = pareto(itineraries(tc, feed["trips"], walk, now), now)

    # Past the live horizon: extrapolate with headway and typical door-to-door time.
    durs = sorted(o["door"] - o["leave_by"] for o in opts)
    dur = durs[len(durs) // 2] if durs else tc["estimate_duration_min"] * 60
    hw = tc["estimate_headway_min"] * 60
    t = (opts[-1]["leave_by"] if opts else now) + hw
    while t < now + 3 * 3600:
        opts.append({"leave_by": t, "door": t + dur, "estimated": True,
                     "label": f"Typical trip (~{round(dur / 60)} min door to door)", "legs": []})
        t += hw

    return {
        "trip": {k: tc[k] for k in ("id", "name", "default_mode", "default_time")},
        "from": CONFIG["places"][tc["from"]], "to": CONFIG["places"][tc["to"]],
        "now": now, "feed_ts": feed["feed_ts"], "errors": feed["errors"],
        "walk": {k: v for k, v in walk.items()}, "walk_source": walk_src,
        "station_names": {k: station(k.split(":")[1])["name"] for k in walk},
        "buffer_min": CONFIG["arrival_buffer_min"], "options": opts,
        "transfers": [{"name": x["name"], "walk_min": x["walk_sec"] / 60, "source": x["walk_source"],
                       "same_platform": x["same_platform"]} for x in tc["transfers"]],
        "refresh_seconds": CONFIG["refresh_seconds"],
    }


# --------------------------------------------------------------------------- on the train

def ride(trip_id, train_id):
    """Live advice for someone already on train `train_id`."""
    tc = TRIPS[trip_id]
    feed = get_trips()
    walk, _ = walk_times(tc)
    now = time.time()
    train = next((t for t in feed["trips"] if t["id"] == train_id), None)
    if not train:
        return {"found": False, "now": now,
                "message": "Can't find that train in the live feed anymore. It may have finished its run, or the feed dropped it. Pick it again from the list."}

    upcoming = sorted(((sid, a, d) for sid, (a, d) in train["stops"].items() if d >= now - 30),
                      key=lambda x: x[1])
    transfer_ids = {s for x in tc["transfers"] for s in x["from_"]}
    stops = [{"name": stop_name(sid), "arr": a, "transfer": sid in transfer_ids, "end": sid in tc["ends"]}
             for sid, a, d in upcoming]
    nxt = next(((sid, a) for sid, a, d in upcoming if a > now), (None, None))  # the stop the train hasn't reached yet

    stay = best_end(tc, train, now - 30, walk)
    options = []
    if stay:
        options.append({"kind": "stay", "door": stay[0], "end_stop": stay[1], "end_name": station(stay[1])["name"],
                        "walk_out": round(tc["ends"][stay[1]]["exit_min"] + walk[f"end:{stay[1]}"]),
                        "text": f"Stay on the {train['route']} to {station(stay[1])['name']}",
                        "arr": stay[2]})
    xfers = []
    for x in tc["transfers"]:
        hit = transfer_arrival(train, x, now - 30)
        if not hit:
            continue
        x_stop, x_arr = hit
        conns = connections(tc, train, x, x_arr, feed["trips"], walk, n=6)
        xfers.append({"name": x["name"], "stop": x_stop, "your_arr": x_arr, "connections": conns[:3], "_all": conns,
                      "walk_min": x["walk_sec"] / 60, "walk_source": x["walk_source"],
                      "same_platform": x["same_platform"],
                      "jump_by": jump_rule(tc, x, train["route"], stay[0], feed["trips"], walk) if stay else None})
        if conns:
            c = min(conns, key=lambda c: c["door"])
            options.append({"kind": "switch", "door": c["door"], "at": x["name"], "x_stop": x_stop, "x_arr": x_arr, **c,
                            "text": f"Switch to the {c['route']} at {x['name']}, then get off at {c['end']}"})

    # Best = earliest door; if tied, the earlier switch (once you're on the faster train, it can't leave without you)
    options.sort(key=lambda o: (round(o["door"] / 30), o.get("x_arr", 9e12)))
    best = options[0] if options else None
    if best and stay and best["kind"] == "switch":
        best["saves_sec"] = stay[0] - best["door"]
    return {"found": True, "now": now, "feed_ts": feed["feed_ts"],
            "train": {"id": train["id"], "route": train["route"], "next_id": nxt[0], "next_arr": nxt[1],
                      "next": stops[0] if stops else None, "stops": stops[:12]},
            "best": best, "stay": next((o for o in options if o["kind"] == "stay"), None),
            "transfers": xfers}


def ride_candidates(trip_id):
    """Trains you might be on right now for this trip (still have a transfer point or end ahead)."""
    tc = TRIPS[trip_id]
    feed = get_trips()
    now = time.time()
    routes = {r for s in tc["starts"].values() for r in s["routes"]}
    relevant = {s for x in tc["transfers"] for s in x["from_"]} | set(tc["ends"])
    starts = set(tc["starts"])
    out = []
    for t in feed["trips"]:
        if t["route"] not in routes:
            continue
        ahead = sorted(((sid, a) for sid, (a, d) in t["stops"].items() if d >= now - 30), key=lambda x: x[1])
        key = next(((sid, a) for sid, a in ahead if sid in relevant), None)
        if not ahead or not key:
            continue
        # skip trains that haven't reached your start stations yet by much (you can't be on them)
        first_start = next((a for sid, a in ahead if sid in starts), None)
        if first_start and first_start > now + 120:
            continue
        out.append({"id": t["id"], "route": t["route"],
                    "next": stop_name(ahead[0][0]), "next_arr": ahead[0][1],
                    "key": stop_name(key[0]), "key_arr": key[1]})
    out.sort(key=lambda c: c["key_arr"])
    return out[:10]


# --------------------------------------------------------------------------- ride watcher + push alerts
#
# Each active ride is re-checked every 15 s on the server (so it works with your phone locked).
# The plan only changes if the current plan becomes impossible or another option is >= 60 s faster
# (stops it flip-flopping on 20-second prediction wobble). Changes, a "next stop" alert as the train
# leaves the station before where you switch or get off, and new MTA alerts are sent as push notifications.

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("America/New_York")
except Exception:
    TZ = None

RIDES = {}
RIDES_LOCK = threading.RLock()
_watcher = {"started": False}
_vapid = {}
CHANGE_MIN_GAIN = 60      # seconds an option must beat the current plan by


def hm(ts):
    from datetime import datetime
    d = datetime.fromtimestamp(ts, TZ)  # TZ needs the tzdata package on Windows
    return f"{d.hour % 12 or 12}:{d.minute:02d}"  # "%-I" isn't portable (fails on Windows)


def vapid():
    """VAPID keys for web push. Set VAPID_PRIVATE_KEY to keep them fixed; otherwise made at startup
    (fine: the page re-subscribes every time you start a ride)."""
    if "v" not in _vapid:
        try:
            import base64
            from py_vapid import Vapid01
            from cryptography.hazmat.primitives import serialization
            pk = os.environ.get("VAPID_PRIVATE_KEY")
            if pk:
                v = Vapid01.from_string(pk)
            else:
                v = Vapid01()
                v.generate_keys()
            raw = v.public_key.public_bytes(serialization.Encoding.X962,
                                            serialization.PublicFormat.UncompressedPoint)
            _vapid.update(v=v, pub=base64.urlsafe_b64encode(raw).rstrip(b"=").decode())
        except Exception as e:
            _vapid.update(v=None, pub=None, err=str(e))
    return _vapid


def send_push(r, title, body):
    v = vapid()
    if not v.get("v") or not r.get("sub"):
        return
    try:
        from pywebpush import webpush, WebPushException
        webpush(subscription_info=r["sub"], data=json.dumps({"title": title, "body": body}),
                vapid_private_key=v["v"], ttl=120, headers={"Urgency": "high"},
                vapid_claims={"sub": "mailto:" + os.environ.get("VAPID_EMAIL", "commute-planner@example.com")})
        r["push_error"] = None
    except Exception as e:
        resp = getattr(e, "response", None)
        if resp is not None and resp.status_code in (404, 410):
            r["sub"] = None  # subscription expired
        r["push_error"] = str(e)[:200]


def emit(r, title, body, kind, push=True):
    r["events"].append({"t": time.time(), "title": title, "body": body, "kind": kind})
    r["events"] = r["events"][-20:]
    if push:
        send_push(r, title, body)


def find_option(snap, plan):
    """The same plan, with refreshed live times. None if it's no longer possible."""
    if plan["kind"] == "stay":
        return snap.get("stay")
    for x in snap["transfers"]:
        if x["name"] == plan["at"]:
            for c in x.get("_all", x["connections"]):
                if c["trip"] == plan["trip"]:
                    return {"kind": "switch", "at": x["name"], "x_stop": x["stop"], "x_arr": x["your_arr"], **c,
                            "text": f"Switch to the {c['route']} at {x['name']}, then get off at {c['end']}"}
    return None


def describe(snap, opt):
    if opt["kind"] == "stay":
        return f"Stay on the {snap['train']['route']}", f"Arrive {hm(opt['door'])}."
    wait = max(0, round(opt["wait_sec"] / 60))
    saves = ""
    if snap.get("stay"):
        s = round((snap["stay"]["door"] - opt["door"]) / 60)
        if s > 0:
            saves = f" Saves {s} min."
    walk = f"Walk ~{opt['walk_sec'] / 60:g} min to its platform. " if opt.get("walk_sec") else ""
    return (f"Switch to the {opt['route']} at {opt['at']}",
            f"{walk}{opt['route']} leaves {hm(opt['dep'])}, {wait} min after you arrive. "
            f"Get off at {opt['end']}, arrive {hm(opt['door'])}.{saves}")


def tick(rid):
    r = RIDES.get(rid)
    if not r:
        return
    if r.get("kind") == "any":
        return tick_any(rid)
    now = time.time()
    snap = ride(r["trip"], r["train"])
    if not snap["found"]:
        r["miss"] += 1
        if r["miss"] >= 8:
            r["done"] = True
        r["snap"], r["t"] = snap, now
        return
    r["miss"] = 0
    plan = r["plan"]

    # You've passed the station where we told you to switch: assume you did, follow the new train.
    if plan and plan["kind"] == "switch" and plan["x_arr"] < now - 30:
        r["train"], r["plan"] = plan["trip"], None
        emit(r, f"Now following your {plan['route']}",
             f"Assuming you switched at {plan['at']}. If you stayed on, tap 'Wrong train?'.", "info", push=False)
        snap = ride(r["trip"], r["train"])
        if not snap["found"]:
            r["snap"], r["t"] = snap, now
            return
        plan = None

    best = snap["best"]
    if best:
        if plan is None:
            r["plan"] = best
        else:
            cur = find_option(snap, plan)
            if cur is None or best["door"] < cur["door"] - CHANGE_MIN_GAIN:
                old = plan
                r["plan"] = best
                if (best["kind"], best.get("at"), best.get("trip")) != (old["kind"], old.get("at"), old.get("trip")):
                    if old["kind"] == "switch":
                        reason = (f"The {old['route']} you were going to catch at {old['at']} is now leaving "
                                  f"{hm(cur['dep'])} (was {hm(old['dep'])}). " if cur else
                                  f"You can't make the {old['route']} at {old['at']} anymore. ")
                    else:
                        reason = "A faster connection just showed up. "
                    title, body = describe(snap, best)
                    emit(r, "Change of plan: " + title, reason + body, "change")
            else:
                # Same plan, fresher times. If the connection slipped >= 3 min, say so (still worth it).
                if plan["kind"] == "switch" and cur["dep"] - plan.get("notified_dep", plan["dep"]) >= 180:
                    title, body = describe(snap, cur)
                    emit(r, f"{cur['route']} at {cur['at']} delayed, still switch",
                         f"(Was {hm(plan.get('notified_dep', plan['dep']))}.) " + body, "change")
                    cur["notified_dep"] = cur["dep"]
                else:
                    cur["notified_dep"] = plan.get("notified_dep", plan.get("dep"))
                r["plan"] = cur

    next_stop_alert(r, snap)

    # New MTA alerts on your lines since the ride started.
    tc = TRIPS[r["trip"]]
    lines = set(tc["routes"])
    for a in get_alerts():
        if a["id"] not in r["seen_alerts"] and lines & set(a["routes"]):
            r["seen_alerts"].add(a["id"])
            emit(r, "MTA alert: " + ", ".join(a["routes"]), plain_alert(a["text"]), "alert")

    r["snap"], r["t"] = snap, now


def next_stop_alert(r, snap):
    """Once the train leaves the station before where you act, say what to do at the next stop:
    switch, get off, or stay on (at switch stations you were told about earlier). Once per stop."""
    p, nid, route = r["plan"], snap["train"].get("next_id"), snap["train"]["route"]
    if p and p["kind"] == "switch":
        r["ever"].add(p["at"])
    if not p or not nid or nid in r["final"]:
        return
    _, body = describe(snap, p)
    if p["kind"] == "switch" and p.get("x_stop") == nid:
        r["final"].add(nid)
        emit(r, f"Next stop: {p['at']}. Switch to the {p['route']}", body, "final")
    elif p["kind"] == "stay" and p.get("end_stop") == nid:
        r["final"].add(nid)
        emit(r, f"Next stop: {p['end_name']}. Get off",
             f"Walk ~{p['walk_out']} min, arrive {hm(p['door'])}.", "final")
    else:
        x = next((x for x in snap["transfers"] if x["stop"] == nid and x["name"] in r["ever"]), None)
        if x:
            r["final"].add(nid)
            emit(r, f"Next stop: {x['name']}. Stay on the {route}",
                 f"Not worth switching here right now. {body}", "final")


def ride_state(rid):
    r = RIDES[rid]
    return {"id": rid, **(r.get("snap") or {"found": False, "message": "Starting…"}),
            "plan": r["plan"], "events": r["events"], "push": bool(r.get("sub")),
            "push_error": r.get("push_error"), "train_id": r["train"]}


def watcher_loop():
    last_ping = 0
    while True:
        time.sleep(15)
        try:
            get_trips()  # refresh feed outside the lock
            with RIDES_LOCK:
                for rid in list(RIDES):
                    r = RIDES[rid]
                    if r.get("done") or time.time() - r["started"] > 3 * 3600:
                        del RIDES[rid]
                        continue
                    try:
                        tick(rid)
                    except Exception as e:
                        r["error"] = str(e)
            # Free hosts sleep after ~15 min with no visits. While a ride is active, visit ourselves.
            url = os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("PUBLIC_URL")
            if RIDES and url and time.time() - last_ping > 240:
                last_ping = time.time()
                try:
                    requests.get(url.rstrip("/") + "/healthz", timeout=10)
                except Exception:
                    pass
        except Exception:
            pass


def ensure_watcher():
    if not _watcher["started"]:
        _watcher["started"] = True
        threading.Thread(target=watcher_loop, daemon=True).start()


def new_ride(trip_id, train_id, sub):
    import secrets
    rid = secrets.token_urlsafe(8)
    with RIDES_LOCK:
        RIDES[rid] = {"trip": trip_id, "train": train_id, "sub": sub, "plan": None, "events": [],
                      "final": set(), "ever": set(), "miss": 0, "started": time.time(),
                      "seen_alerts": {a["id"] for a in get_alerts()}}
        tick(rid)
    ensure_watcher()
    return rid


# ---- rides on "Anywhere" trips: the decision is "where do I get off (and what do I catch)"

def any_title(o, route):
    if o.get("next_trip"):
        return f"Get off at {o['alight_name']}, take the {o['next_route']}"
    return f"Stay on the {route} to {o['alight_name']}"


def any_body(o):
    if o.get("next_trip"):
        walk = "" if o["same_platform"] else f", walk ~{o['walk_sec'] / 60:g} min to its platform"
        more = f" Then {o['more_rides'] - 1} more switch(es)." if o["more_rides"] > 1 else ""
        return (f"Off at {o['alight_name']} {hm(o['alight_arr'])}{walk}. The {o['next_route']} leaves "
                f"{o['next_board']} {hm(o['next_dep'])}.{more} Arrive {hm(o['door'])}.")
    return f"Off at {o['alight_name']} {hm(o['alight_arr'])}, walk {o['walk_from_end']:g} min. Arrive {hm(o['door'])}."


def tick_any(rid):
    r = RIDES[rid]
    now = time.time()
    feed = get_trips()
    res = router.ride_decisions(feed["trips"], r["train"], r["egress"], S_ANY, now, r.get("board"))
    if not res:
        r["miss"] += 1
        if r["miss"] >= 8:
            r["done"] = True
        r["snap"], r["t"] = {"found": False, "kind": "any",
                             "message": "Can't find that train in the live feed. Pick it again."}, now
        return
    r["miss"] = 0
    plan = r["plan"]
    # Passed the stop where we said to get off and switch: assume you did, follow the new train.
    if plan and plan.get("next_trip") and plan["alight_arr"] < now - 30:
        r["train"], r["plan"], r["board"] = plan["next_trip"], None, plan.get("next_board_stop")
        r["final"].clear(); r["ever"].clear()
        emit(r, f"Now following your {plan['next_route']}",
             f"Assuming you switched at {plan['alight_name']}. If not, tap 'Wrong train?'.", "info", push=False)
        res = router.ride_decisions(feed["trips"], r["train"], r["egress"], S_ANY, now, r.get("board"))
        if not res:
            r["snap"], r["t"] = {"found": False, "kind": "any", "message": "Looking for your new train…"}, now
            return
        plan = None
    opts, route = res["options"], res["train"]["route"]
    best = opts[0] if opts else None
    if best:
        if plan is None:
            r["plan"] = best
        else:
            cur = next((o for o in opts if o["alight"] == plan["alight"]), None)
            if cur is None or best["door"] < cur["door"] - CHANGE_MIN_GAIN:
                if best["alight"] != plan["alight"]:
                    reason = (f"Getting off at {plan['alight_name']} now gets you there {hm(cur['door'])} "
                              f"(was {hm(plan['door'])}). " if cur else
                              f"Getting off at {plan['alight_name']} doesn't work anymore. ")
                    emit(r, "Change of plan: " + any_title(best, route), reason + any_body(best), "change")
                r["plan"] = best
            else:
                was = plan.get("notified_door", plan["door"])
                if cur["door"] - was >= 180:
                    emit(r, f"Delay, but still: {any_title(cur, route)}", f"(Was arriving {hm(was)}.) " + any_body(cur), "change")
                    cur["notified_door"] = cur["door"]
                else:
                    cur["notified_door"] = was
                r["plan"] = cur
    p = r["plan"]
    if p:
        r["ever"].add(p["alight"])
    # "Next stop" alert once the train leaves the station before where you get off (or were told to)
    train = next((t for t in feed["trips"] if t["id"] == r["train"]), None)
    nid = next((s for s, a, d in train["seq"] if a > now), None) if train else None
    if p and nid and nid not in r["final"] and nid in r["ever"]:
        r["final"].add(nid)
        if nid == p["alight"]:
            emit(r, f"Next stop: {p['alight_name']}. Get off" + (f", take the {p['next_route']}" if p.get("next_trip") else ""),
                 any_body(p), "final")
        else:
            emit(r, f"Next stop: {router.station_label(nid)}. Stay on the {route}",
                 "Not worth getting off here right now. " + any_body(p), "final")
    # alerts only for the train you're on and the ones your plan switches to (not the alternatives)
    by_id = {t["id"]: t for t in feed["trips"]}
    def term(tid):
        t = by_id.get(tid)
        return router.station_label(t["seq"][-1][0]) if t and t.get("seq") else ""
    legs = [(route, term(r["train"]))] + [(l["route"], term(l["trip"])) for l in (p or {}).get("legs", []) if l.get("trip")]
    for a in get_alerts():
        if a["id"] not in r["seen_alerts"] and alert_applies(a, legs):
            r["seen_alerts"].add(a["id"])
            emit(r, "MTA alert: " + ", ".join(x for x in a["routes"] if x in {lr for lr, _ in legs}), plain_alert(a["text"]), "alert")
    later = [router.leg_path(feed["trips"], l) for l in (p or {}).get("legs", []) if l.get("trip")]
    r["snap"], r["t"] = {"found": True, "kind": "any", "train": res["train"], "options": opts[:4],
                         "board": res.get("board"), "later": [x for x in later if x],
                         "dest": r["dst"]["name"], "dst": {"lat": r["dst"]["lat"], "lng": r["dst"]["lng"]}}, now


def new_ride_any(train_id, dst, sub, board=None):
    import secrets
    rid = secrets.token_urlsafe(8)
    egress = router.egress_only(dst, S_ANY, GOOGLE_KEY)
    with RIDES_LOCK:
        RIDES[rid] = {"kind": "any", "dst": dst, "egress": egress, "train": train_id, "sub": sub, "board": board,
                      "plan": None, "events": [], "final": set(), "ever": set(), "miss": 0,
                      "started": time.time(), "seen_alerts": {a["id"] for a in get_alerts()}}
        tick(rid)
    ensure_watcher()
    return rid


# --------------------------------------------------------------------------- alerts

_alert_cache = {"t": 0, "data": []}


def plain_alert(text):
    """MTA alert text for a notification: '[2][4]  delays\\n' -> '2 4 delays', max 200 chars."""
    import re
    text = re.sub(r"\]\s*\[", " ", text)
    text = re.sub(r"\[([^\]]{1,20})\]", r"\1", text)
    return " ".join(text.split())[:200]


_STATION_NAMES = None


def alert_applies(a, legs):
    """Is this MTA alert about one of your trains? legs: [(route, terminal name)] of the train you're on
    and the ones you'll switch to. MTA alerts carry only the line, so the direction comes from the text:
    'Coney Island-Stillwell Av-bound [Q] trains…' doesn't concern a Q heading to 96 St."""
    global _STATION_NAMES
    mine = [(r, term) for r, term in legs if r in a["routes"]]
    if not mine:
        return False
    if _STATION_NAMES is None:  # full names, plus the short forms MTA uses ("Coney Island", "Astoria", "Bay Ridge")
        full = {v[0] for v in router.STATIONS.values()}
        _STATION_NAMES = full | {n.split("-")[0] for n in full if "-" in n and len(n.split("-")[0]) >= 4}
    low = a["text"].lower()
    bound = {n.lower() for n in _STATION_NAMES if f"{n.lower()}-bound" in low}
    if not bound:
        return True  # no direction named (or "Manhattan-bound" etc.): keep it
    return any(term.lower() in bound or term.split("-")[0].lower() in bound for _, term in mine)


def get_alerts():
    if time.time() - _alert_cache["t"] < 60:
        return _alert_cache["data"]
    out = []
    try:
        j = requests.get(ALERTS_URL, timeout=10).json()
        now = time.time()
        for ent in j.get("entity", []):
            a = ent.get("alert", {})
            hit = sorted({router.route_name(ie["route_id"]) for ie in a.get("informed_entity", []) if ie.get("route_id")})
            if not hit:
                continue
            periods = a.get("active_period", [])
            if periods and not any(int(p.get("start", 0)) <= now <= int(p.get("end") or 9e12) for p in periods):
                continue
            text = next((tr["text"] for tr in a.get("header_text", {}).get("translation", [])
                         if tr.get("language") in ("en", None)), "")
            if text:
                out.append({"id": ent.get("id") or text, "routes": hit, "text": text})
    except Exception as e:
        out = [{"id": "error", "routes": [], "text": f"Couldn't load alerts: {e}"}]
    _alert_cache.update(t=time.time(), data=out)
    return out


# --------------------------------------------------------------------------- web

app = Flask(__name__, static_folder=str(BASE / "static"))
from werkzeug.middleware.proxy_fix import ProxyFix  # noqa: E402
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)  # Render's proxy: real client IP and https
accounts.init(app)
# open without signing in: the page itself (it shows the sign-in screen), PWA files, and the sign-in API
PUBLIC_PATHS = {"/", "/healthz", "/sw.js", "/manifest.json", "/icon-192.png", "/icon-512.png", "/apple-touch-icon.png",
                "/api/auth/config", "/api/auth/signup", "/api/auth/login", "/api/auth/google", "/api/auth/google/redirect",
                "/api/auth/logout", "/privacy"}


@app.get("/healthz")
def healthz():
    # also says whether the push key survives restarts (VAPID_PRIVATE_KEY set); the key itself is never shown
    return "ok (push key: fixed)" if os.environ.get("VAPID_PRIVATE_KEY") else "ok (push key: temporary)"


@app.get("/sw.js")
def sw():
    resp = send_from_directory(app.static_folder, "sw.js")
    resp.headers["Service-Worker-Allowed"] = "/"
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.get("/manifest.json")
def manifest():
    return send_from_directory(app.static_folder, "manifest.json")


@app.get("/icon-<int:size>.png")
def icon(size):
    return send_from_directory(app.static_folder, f"icon-{size}.png")


@app.get("/apple-touch-icon.png")  # iPhone home-screen icon (iOS also asks for this path on its own)
def apple_icon():
    return send_from_directory(app.static_folder, "apple-touch-icon.png")


@app.get("/api/push-key")
def api_push_key():
    return jsonify({"key": vapid().get("pub"), "error": vapid().get("err")})


@app.post("/api/push-test")  # sends a sample notification 5 s later, so there's time to lock the phone
def api_push_test():
    if accounts.limited(("push-test", accounts.session.get("uid")), 10, 600):
        return accounts.too_many()
    sub = (request.get_json(force=True) or {}).get("sub")
    if not sub or not vapid().get("v"):
        return jsonify({"error": "push not available"}), 400
    threading.Timer(5, send_push, ({"sub": sub}, "Test notification",
                                   "Next stop: 36 St. Switch to the D")).start()
    return jsonify({"ok": True})


@app.post("/api/rides")
def api_rides_create():
    j = request.get_json(force=True)
    if j.get("kind") == "any":
        d = j.get("dst") or {}
        if not j.get("train") or "lat" not in d:
            return jsonify({"error": "need train and dst"}), 400
        rid = new_ride_any(j["train"], {"name": d.get("name", "destination"), "lat": float(d["lat"]),
                                        "lng": float(d["lng"])}, j.get("sub"), j.get("board") or None)
    elif j.get("trip") not in TRIPS or not j.get("train"):
        return jsonify({"error": "need trip and train"}), 400
    else:
        rid = new_ride(j["trip"], j["train"], j.get("sub"))
    with RIDES_LOCK:
        uid = accounts.session.get("uid")
        RIDES[rid]["uid"] = uid
        # one ride per person (and per phone): starting again replaces the old ride, so alerts aren't sent twice
        ep = (j.get("sub") or {}).get("endpoint")
        for k in [k for k, x in RIDES.items() if k != rid and (x.get("uid") == uid or (ep and (x.get("sub") or {}).get("endpoint") == ep))]:
            RIDES[rid]["seen_alerts"] |= RIDES.pop(k).get("seen_alerts", set())
        return jsonify(ride_state(rid))


def my_ride(rid):
    """The ride if it exists and is yours (someone else's ride id looks the same as a missing one)."""
    r = RIDES.get(rid)
    return r if r and r.get("uid") == accounts.session.get("uid") else None


@app.get("/api/rides/<rid>")
def api_rides_get(rid):
    with RIDES_LOCK:
        if not my_ride(rid):
            return jsonify({"error": "no such ride (server restarted?)"}), 404
        if time.time() - RIDES[rid].get("t", 0) > 10:
            tick(rid)
        return jsonify(ride_state(rid))


@app.post("/api/rides/<rid>/train")
def api_rides_train(rid):
    with RIDES_LOCK:
        if not my_ride(rid):
            return jsonify({"error": "no such ride"}), 404
        r = RIDES[rid]
        r.update(train=request.get_json(force=True)["train"], plan=None, miss=0, board=None)  # picked while on it
        r["final"].clear(); r["ever"].clear()
        tick(rid)
        return jsonify(ride_state(rid))


@app.delete("/api/rides/<rid>")
def api_rides_delete(rid):
    with RIDES_LOCK:
        if my_ride(rid):
            RIDES.pop(rid, None)
    return jsonify({"ok": True})


@app.before_request
def need_login():
    """Everything except the page, PWA files and the sign-in API needs a signed-in user."""
    if request.path in PUBLIC_PATHS or request.path.startswith("/static/"):
        return None
    if accounts.current_user() is None:
        return jsonify({"error": "Sign in first."}), 401
    return None


@app.get("/api/ride")
def api_ride():
    tid, train = request.args.get("trip", ""), request.args.get("train", "")
    if tid not in TRIPS:
        return jsonify({"error": f"unknown trip {tid}"}), 404
    return jsonify(ride(tid, train))


@app.get("/api/ride-candidates")
def api_ride_candidates():
    tid = request.args.get("trip", "")
    if tid not in TRIPS:
        return jsonify({"error": f"unknown trip {tid}"}), 404
    return jsonify(ride_candidates(tid))


@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/privacy")  # linked from the Google sign-in consent screen
def privacy():
    return send_from_directory(app.static_folder, "privacy.html")


@app.get("/api/trips")
def api_trips():
    return jsonify([{"id": t["id"], "name": t["name"]} for t in CONFIG["trips"]])


@app.get("/api/plan")
def api_plan():
    tid = request.args.get("trip", CONFIG["trips"][0]["id"])
    if tid not in TRIPS:
        return jsonify({"error": f"unknown trip {tid}"}), 404
    return jsonify(build_plan(tid))


_any_cache = {}


_suggest_cache = {}


@app.get("/api/places/suggest")
def api_places_suggest():
    """Type-ahead for From / To: Google Places Autocomplete, limited to NYC, nearest first when we know where you are."""
    q = request.args.get("q", "").strip()[:100]
    if len(q) < 2 or not GOOGLE_KEY:
        return jsonify([])
    if accounts.limited(("suggest", accounts.session.get("uid")), 300, 600):
        return accounts.too_many()
    try:
        lat, lng = float(request.args["lat"]), float(request.args["lng"])
    except (KeyError, ValueError):
        lat = lng = None
    ck = (q.lower(), lat and round(lat, 2), lng and round(lng, 2))
    hit = _suggest_cache.get(ck)
    if hit and time.time() - hit[0] < 600:
        return jsonify(hit[1])
    body = {"input": q, "includedRegionCodes": ["us"],
            "locationRestriction": {"rectangle": {"low": {"latitude": 40.49, "longitude": -74.27},
                                                  "high": {"latitude": 40.92, "longitude": -73.68}}}}
    if lat is not None and 40.4 < lat < 41 and -74.4 < lng < -73.6:
        body["origin"] = {"latitude": lat, "longitude": lng}
    if request.args.get("s"):
        body["sessionToken"] = request.args["s"][:64]
    try:
        r = requests.post("https://places.googleapis.com/v1/places:autocomplete", json=body, timeout=6,
                          headers={"X-Goog-Api-Key": GOOGLE_KEY, "Content-Type": "application/json"})
        out = []
        for sg in r.json().get("suggestions", [])[:5] if r.ok else []:
            pp = sg.get("placePrediction") or {}
            sf = pp.get("structuredFormat") or {}
            main, sub = sf.get("mainText", {}).get("text", ""), sf.get("secondaryText", {}).get("text", "")
            if main:
                out.append({"main": main, "sub": sub.replace(", USA", ""),
                            "text": main + (", " + sub.replace(", USA", "") if sub else ""),
                            "m": pp.get("distanceMeters")})
    except Exception:
        out = []
    if len(_suggest_cache) > 2000:
        _suggest_cache.clear()
    _suggest_cache[ck] = (time.time(), out)
    return jsonify(out)


@app.get("/api/any/plan")
def api_any_plan():
    f, t = request.args.get("from", ""), request.args.get("to", "")
    if not f or not t:
        return jsonify({"error": "Enter both From and To."}), 400
    if accounts.limited(("plan", accounts.session.get("uid")), 120, 600):  # auto-refresh is ~20 per 10 min
        return accounts.too_many()
    try:
        src, dst = router.geocode(f, GOOGLE_KEY), router.geocode(t, GOOGLE_KEY)
    except Exception as e:
        return jsonify({"error": str(e)}), 400
    k = (round(src["lat"], 4), round(src["lng"], 4), round(dst["lat"], 4), round(dst["lng"], 4))
    c = _any_cache.get(k)
    if c and time.time() - c["now"] < 20:
        return jsonify(c)
    feed = get_trips()
    res = router.plan(feed["trips"], src, dst, S_ANY, GOOGLE_KEY)
    out = {"src": src, "dst": dst, "now": time.time(), "feed_ts": feed["feed_ts"], "errors": feed["errors"],
           "buffer_min": CONFIG["arrival_buffer_min"], "refresh_seconds": CONFIG["refresh_seconds"],
           "walk_source": "Google Maps" if GOOGLE_KEY else "estimated from distance (no Google key)", **res}
    _any_cache[k] = out
    if len(_any_cache) > 500:  # many users: keep only recent plans
        for old in [x for x, v in _any_cache.items() if time.time() - v["now"] > 60]:
            _any_cache.pop(old, None)
    return jsonify(out)


@app.get("/api/any/candidates")
def api_any_candidates():
    try:
        lat, lng = float(request.args["lat"]), float(request.args["lng"])
    except Exception:
        return jsonify({"error": "need lat,lng"}), 400
    return jsonify(router.candidates_near(get_trips()["trips"], lat, lng, time.time()))


def _latlng():
    try:
        return float(request.args["lat"]), float(request.args["lng"])
    except Exception:
        return None, None


@app.get("/api/stations/search")
def api_station_search():
    lat, lng = _latlng()
    return jsonify(router.station_search(request.args.get("q", ""), lat, lng))


@app.get("/api/stations/nearby")
def api_station_nearby():
    lat, lng = _latlng()
    if lat is None:
        return jsonify({"error": "need lat,lng"}), 400
    return jsonify(router.stations_near(lat, lng))


@app.get("/api/stations/<cid>/arrivals")
def api_station_arrivals(cid):
    feed = get_trips()
    res = router.arrivals(feed["trips"], cid, time.time())
    if res is None:
        return jsonify({"error": "unknown station"}), 404
    res.update(now=time.time(), feed_ts=feed["feed_ts"], errors=feed["errors"])
    return jsonify(res)


@app.get("/api/trains/<path:tid>/stops")  # a train's next stops, from the station you're looking at
def api_train_stops(tid):
    feed = get_trips()
    res = router.upcoming_stops(feed["trips"], tid, request.args.get("from", ""), time.time())
    if res is None:
        return jsonify({"error": "That train isn't in the live data anymore."}), 404
    res["now"] = time.time()
    return jsonify(res)


@app.get("/api/alerts")
def api_alerts():
    want = set((request.args.get("routes") or ",".join(CONFIG["alert_routes"])).split(","))
    return jsonify([a for a in get_alerts() if want & set(a["routes"])])



if __name__ == "__main__":
    # host 0.0.0.0 so your phone on the same Wi-Fi can open http://<laptop-ip>:5050
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5050)), debug=False)
