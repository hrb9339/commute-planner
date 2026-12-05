"""
General NYC subway router for the "Anywhere" tab.

Finds the earliest door-to-door arrival between any two points using live MTA predictions:
  walk to any nearby station -> up to `max_rides` trains (switching same-platform or walking between
  platforms, using MTA's published transfer times) -> walk from any station near the destination.

Algorithm: RAPTOR (round-based public transit routing) over the live trip predictions.
Round k = best arrival using exactly k trains. No transfer penalty: the fastest door time wins,
but options with fewer switches are kept if they're close.
"""
import json
import math
import time
from pathlib import Path

import requests

BASE = Path(__file__).parent
STATIONS = json.loads((BASE / "stations.json").read_text(encoding="utf-8"))       # parent -> [name, lat, lng, lines]
MTA_TRANSFERS = json.loads((BASE / "mta_transfers.json").read_text(encoding="utf-8"))  # "P|Q" -> seconds
INF = float("inf")

ROUTE_ALIAS = {"FX": "F", "6X": "6", "7X": "7", "GS": "S", "FS": "S", "H": "S", "SI": "SIR"}


def route_name(r):
    return ROUTE_ALIAS.get(r, r)


def parent(stop):
    return stop[:-1] if stop[-1:] in ("N", "S") else stop


def station_label(stop):
    s = STATIONS.get(parent(stop))
    return s[0] if s else stop


def line_tokens(s):
    """'2345SI' -> ['2','3','4','5','SIR'] (SI is the only two-letter code in stations.json)."""
    out, i = [], 0
    while i < len(s):
        if s[i:i + 2] == "SI":
            out.append("SIR"); i += 2
        else:
            out.append(s[i]); i += 1
    return out


def station_label_long(stop):
    s = STATIONS.get(parent(stop))
    if not s:
        return stop
    return f"{s[0]} ({' '.join(line_tokens(s[3]))})" if s[3] else s[0]


class Settings:
    def __init__(self, cfg):
        a = cfg.get("anywhere", {})
        self.access_sec = a.get("station_access_min", 1.5) * 60
        self.access_overrides = {k: v * 60 for k, v in a.get("station_access_overrides", {}).items()}
        self.radius_m = a.get("radius_m", 1200)
        self.max_stations = a.get("max_stations", 8)
        self.max_rides = a.get("max_rides", 3)
        self.gap = cfg.get("transfer_gap_min", 0.5) * 60
        self.margin = cfg.get("walk_margin_min", 1.0) * 60
        self.same_station_sec = a.get("same_station_switch_min", 2.0) * 60
        self.speed = a.get("walk_speed_m_per_min", 80) / 60.0
        self.detour = a.get("detour_factor", 1.3)
        self.horizon = a.get("horizon_min", 45) * 60
        self.step = a.get("step_min", 3) * 60
        self.max_walk_only_m = a.get("walk_only_max_m", 2500)

    def station_access(self, p):
        return self.access_overrides.get(p, self.access_sec)


# --------------------------------------------------------------------------- footpaths

_foot = {}


def footpaths(S):
    """platform -> [(platform, seconds)] including staying on the same platform."""
    if _foot:
        return _foot
    plats = lambda p: (p + "N", p + "S")
    for p in STATIONS:
        for d in plats(p):
            _foot.setdefault(d, []).append((d, S.gap))
    for key, w in MTA_TRANSFERS.items():
        P, Q = key.split("|")
        if P not in STATIONS or Q not in STATIONS:
            continue
        for a in plats(P):
            for b in plats(Q):
                if a == b:
                    continue
                if P == Q and a[-1] == b[-1]:
                    continue  # same platform id handled above
                if P == Q:
                    sec = (w if w > 0 else S.same_station_sec) + S.margin
                else:
                    sec = (w if w > 0 else S.same_station_sec) + S.margin
                _foot.setdefault(a, []).append((b, sec))
    return _foot


# --------------------------------------------------------------------------- places & walking

_geo_cache = {}


def haversine(a_lat, a_lng, b_lat, b_lng):
    R = 6371000
    p1, p2 = math.radians(a_lat), math.radians(b_lat)
    dp, dl = p2 - p1, math.radians(b_lng - a_lng)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(math.sqrt(h))


def trim(cache, cap=5000):
    """Many users: drop the oldest half of a cache once it's big (dicts keep insertion order)."""
    if len(cache) > cap:
        for k in list(cache)[:cap // 2]:
            cache.pop(k, None)


def geocode(text, key):
    """'lat,lng' or an address/place name -> {name, lat, lng}."""
    t, _, label = text.strip().partition("|")  # "lat,lng|Home": a saved place, named
    t, label = t.strip(), label.strip()[:40]
    try:
        lat, lng = (float(x) for x in t.lstrip("@").split(","))
        if 40 < lat < 41.2 and -74.5 < lng < -73.4:
            name = label or ("Current location" if t.startswith("@") else f"{lat:.5f}, {lng:.5f}")
            return {"name": name, "lat": lat, "lng": lng}
    except ValueError:
        pass
    if t in _geo_cache:
        return _geo_cache[t]
    trim(_geo_cache)
    if not key:
        raise ValueError("Addresses need a Google Maps key. You can also use 'my location' or type lat,lng.")
    res = None
    try:  # Places API (New) text search, biased to NYC
        r = requests.post("https://places.googleapis.com/v1/places:searchText", timeout=10,
                          headers={"X-Goog-Api-Key": key,
                                   "X-Goog-FieldMask": "places.location,places.formattedAddress,places.displayName"},
                          json={"textQuery": t, "maxResultCount": 1,
                                "locationBias": {"circle": {"center": {"latitude": 40.73, "longitude": -73.95},
                                                            "radius": 40000.0}}})
        if r.ok and r.json().get("places"):
            p = r.json()["places"][0]
            res = {"name": p.get("displayName", {}).get("text") or p.get("formattedAddress"),
                   "address": p.get("formattedAddress"),
                   "lat": p["location"]["latitude"], "lng": p["location"]["longitude"]}
    except Exception:
        pass
    if not res:  # fall back to the Geocoding API
        r = requests.get("https://maps.googleapis.com/maps/api/geocode/json", timeout=10,
                         params={"address": t, "key": key, "bounds": "40.49,-74.27|40.92,-73.68"})
        j = r.json()
        if j.get("results"):
            g = j["results"][0]
            res = {"name": g["formatted_address"].split(",")[0], "address": g["formatted_address"],
                   "lat": g["geometry"]["location"]["lat"], "lng": g["geometry"]["location"]["lng"]}
    if not res:
        raise ValueError(f"Couldn't find '{t}'. Enable the Places API (New) or Geocoding API for your key.")
    _geo_cache[t] = res
    return res


def reverse_geocode(lat, lng, key):
    """Street address for a point (Geocoding API), or None if there's no key or the API isn't enabled."""
    k = f"rev:{lat:.5f},{lng:.5f}"
    if k in _geo_cache:
        return _geo_cache[k]
    if not key:
        return None
    try:
        r = requests.get("https://maps.googleapis.com/maps/api/geocode/json", timeout=10,
                         params={"latlng": f"{lat},{lng}", "key": key, "result_type": "street_address|premise"})
        res = r.json().get("results") or []
        addr = res[0]["formatted_address"] if res else None
    except Exception:
        addr = None
    if not addr:  # Geocoding API not enabled: use the closest place's address (Places API New), as a label only
        try:
            r = requests.post("https://places.googleapis.com/v1/places:searchNearby", timeout=10,
                              headers={"X-Goog-Api-Key": key, "X-Goog-FieldMask": "places.formattedAddress"},
                              json={"maxResultCount": 1, "rankPreference": "DISTANCE",
                                    "locationRestriction": {"circle": {"center": {"latitude": lat, "longitude": lng},
                                                                       "radius": 60.0}}})
            pl = r.json().get("places") or []
            addr = f"Near {pl[0]['formattedAddress']}" if pl else None
        except Exception:
            addr = None
    if addr:
        trim(_geo_cache)
        _geo_cache[k] = addr
    return addr


def nearby_stations(lat, lng, S):
    out = []
    for p, (name, slat, slng, _) in STATIONS.items():
        d = haversine(lat, lng, slat, slng)
        if d <= S.radius_m:
            out.append((d, p))
    if len(out) < 2:  # nothing close: widen
        out = sorted((haversine(lat, lng, s[1], s[2]), p) for p, s in STATIONS.items())[:3]
    out.sort()
    return [(p, d) for d, p in out[:S.max_stations]]


_walk_cache = {}


def walk_seconds(points_from, points_to, S, key):
    """{(i, j): seconds} walking. Google Routes matrix if key, else distance estimate. Cached."""
    out, todo_o, todo_d = {}, [], []
    for i, a in enumerate(points_from):
        for j, b in enumerate(points_to):
            k = (round(a[0], 5), round(a[1], 5), round(b[0], 5), round(b[1], 5))
            if k in _walk_cache:
                out[(i, j)] = _walk_cache[k]
            else:
                out[(i, j)] = haversine(*a, *b) * S.detour / S.speed  # estimate, maybe refined below
                todo_o.append(i); todo_d.append(j)
    if key and todo_o:
        trim(_walk_cache)
        oi, dj = sorted(set(todo_o)), sorted(set(todo_d))
        wp = lambda p: {"waypoint": {"location": {"latLng": {"latitude": p[0], "longitude": p[1]}}}}
        try:
            r = requests.post("https://routes.googleapis.com/distanceMatrix/v2:computeRouteMatrix", timeout=12,
                              headers={"X-Goog-Api-Key": key,
                                       "X-Goog-FieldMask": "originIndex,destinationIndex,duration,condition"},
                              json={"origins": [wp(points_from[i]) for i in oi],
                                    "destinations": [wp(points_to[j]) for j in dj], "travelMode": "WALK"})
            if r.ok:
                for el in r.json():
                    if el.get("condition") == "ROUTE_EXISTS":
                        i, j = oi[el["originIndex"]], dj[el["destinationIndex"]]
                        sec = int(el["duration"].rstrip("s"))
                        out[(i, j)] = sec
                        a, b = points_from[i], points_to[j]
                        _walk_cache[(round(a[0], 5), round(a[1], 5), round(b[0], 5), round(b[1], 5))] = sec
        except Exception:
            pass
    return out


def access_egress(src, dst, S, key):
    """Walking + station entry/exit seconds: access {parent: sec}, egress {parent: sec}, walk-only sec."""
    a_st = nearby_stations(src["lat"], src["lng"], S)
    e_st = nearby_stations(dst["lat"], dst["lng"], S)
    sp = lambda p: (STATIONS[p][1], STATIONS[p][2])
    w1 = walk_seconds([(src["lat"], src["lng"])], [sp(p) for p, _ in a_st], S, key)
    w2 = walk_seconds([sp(p) for p, _ in e_st], [(dst["lat"], dst["lng"])], S, key)
    access = {p: {"walk": w1[(0, j)], "sec": w1[(0, j)] + S.station_access(p)} for j, (p, _) in enumerate(a_st)}
    egress = {p: {"walk": w2[(i, 0)], "sec": w2[(i, 0)] + S.station_access(p)} for i, (p, _) in enumerate(e_st)}
    walk_only = None
    d = haversine(src["lat"], src["lng"], dst["lat"], dst["lng"])
    if d <= S.max_walk_only_m:
        walk_only = walk_seconds([(src["lat"], src["lng"])], [(dst["lat"], dst["lng"])], S, key)[(0, 0)]
    return access, egress, walk_only


def egress_only(dst, S, key):
    e_st = nearby_stations(dst["lat"], dst["lng"], S)
    sp = lambda p: (STATIONS[p][1], STATIONS[p][2])
    w2 = walk_seconds([sp(p) for p, _ in e_st], [(dst["lat"], dst["lng"])], S, key)
    return {p: {"walk": w2[(i, 0)], "sec": w2[(i, 0)] + S.station_access(p)} for i, (p, _) in enumerate(e_st)}


# --------------------------------------------------------------------------- RAPTOR

def prep(trips):
    """Add an ordered stop sequence to each live trip (once per feed refresh)."""
    for t in trips:
        if "seq" not in t:
            t["seq"] = sorted(((s, a, d) for s, (a, d) in t["stops"].items() if s[-1:] in ("N", "S")),
                              key=lambda x: x[1])
    return trips


def raptor(trips, S, egress, ready0=None, arr1=None, max_rides=None):
    """
    ready0: {platform: (time, label)}: where you can board at round 0 (after walking in).
    arr1:   {platform: (time, label)}: already on a train (ride mode): arrivals for round 1.
    egress: {parent: {"sec": exit+walk}}
    Returns best journey per number of rides: {k: (door, platform, k)} plus the label tables.
    """
    foot = footpaths(S)
    K = max_rides or S.max_rides
    ready = [dict()]
    ready_par = [dict()]
    arr_par = [None]
    if ready0:
        for p, (t, lbl) in ready0.items():
            ready[0][p] = t
            ready_par[0][p] = ("seed", lbl)
    best_door = INF
    results = {}
    tau = {}  # best arrival at each platform over all rounds: a journey with more rides must beat it

    def finish_round(k, arr_k):
        nonlocal best_door
        rk, rp = {}, {}
        for q, a in arr_k.items():
            tau[q] = min(tau.get(q, INF), a)
            for q2, sec in foot.get(q, [(q, S.gap)]):
                v = a + sec
                if v < rk.get(q2, INF):
                    rk[q2] = v
                    rp[q2] = (q, sec)
            e = egress.get(parent(q))
            if e:
                door = a + e["sec"]
                if door < results.get(k, (INF,))[0]:
                    results[k] = (door, q, k)
                best_door = min(best_door, door)
        ready.append(rk)
        ready_par.append(rp)

    start_k = 1
    if arr1:
        arr_k = {p: t for p, (t, lbl) in arr1.items()}
        arr_par.append({p: ("onboard", lbl) for p, (t, lbl) in arr1.items()})
        finish_round(1, arr_k)
        start_k = 2

    for k in range(start_k, K + 1):
        prev = ready[k - 1]
        if not prev:
            break
        arr_k, par_k = {}, {}
        for t in trips:
            boarded = None
            for s, a, d in t["seq"]:
                if boarded:
                    # skip arrivals that can't beat the best door time already found, or an arrival
                    # with fewer rides (else e.g. "R the wrong way, then R back" ties the direct R)
                    if a < arr_k.get(s, INF) and a < tau.get(s, INF) and a < best_door:
                        arr_k[s] = a
                        par_k[s] = (t["id"], t["route"], boarded[0], boarded[1], a)
                else:
                    r = prev.get(s)
                    if r is not None and r <= d:  # board at the first stop we reach before it leaves
                        boarded = (s, d)
        arr_par.append(par_k)
        finish_round(k, arr_k)
    return results, ready_par, arr_par


def reconstruct(k, q, ready_par, arr_par):
    """-> list of legs, earliest first. Ride legs and walk legs between platforms."""
    legs = []
    while k >= 1:
        par = arr_par[k][q]
        if par[0] == "onboard":
            legs.append({"type": "onboard", "label": par[1], "to_stop": q})
            break
        trip_id, route, bs, bt, a = par
        legs.append({"type": "ride", "trip": trip_id, "route": route, "from_stop": bs, "dep": bt,
                     "to_stop": q, "arr": a})
        rp = ready_par[k - 1].get(bs)
        if rp is None:
            break
        if rp[0] == "seed":
            legs.append({"type": "access", "label": rp[1], "stop": bs})
            break
        q_prev, sec = rp
        if q_prev != bs:
            legs.append({"type": "transfer", "from_stop": q_prev, "to_stop": bs, "sec": sec})
        q, k = q_prev, k - 1
    legs.reverse()
    return legs


# --------------------------------------------------------------------------- planning

def describe(legs, egress_p, egress_info, S=None):
    rides = [l for l in legs if l["type"] == "ride"]
    names = " → ".join(route_name(l["route"]) for l in rides)
    switch_at = [station_label(l["from_stop"]) for l in rides[1:]]
    end = station_label(rides[-1]["to_stop"]) if rides else ""
    label = names + (f" (switch at {', '.join(switch_at)})" if switch_at else "") + f" → {end}"
    out_legs = []
    for i, l in enumerate(legs):
        if l["type"] == "ride":
            out_legs.append({"route": route_name(l["route"]), "from": station_label(l["from_stop"]), "dep": l["dep"],
                             "to": station_label(l["to_stop"]), "arr": l["arr"],
                             "trip": l["trip"], "from_stop": l["from_stop"], "to_stop": l["to_stop"]})
        elif l["type"] == "transfer":
            same = parent(l["from_stop"]) == parent(l["to_stop"])
            out_legs.append({"walk": True, "sec": max(0, l["sec"] - (S.margin if S else 0)),
                             "text": f"walk to the {'other' if same else station_label(l['to_stop'])} platform"})
    return label, out_legs, len(rides)


def plan(trips, src, dst, S, key, now=None):
    """Options for leaving between now and now + horizon."""
    now = now or time.time()
    prep(trips)
    access, egress, walk_only = access_egress(src, dst, S, key)
    found = {}
    trip_by_id = {t["id"]: t for t in trips}
    t0 = now
    # rerun RAPTOR for start times every step_min so later departures show up too
    while t0 <= now + S.horizon:
        ready0 = {}
        for p, a in access.items():
            for d in (p + "N", p + "S"):
                ready0[d] = (t0 + a["sec"], p)
        results, rpar, apar = raptor(trips, S, egress, ready0=ready0)
        for k, (door, q, _) in results.items():
            legs = reconstruct(k, q, rpar, apar)
            rides = [l for l in legs if l["type"] == "ride"]
            if not rides:
                continue
            acc = next((l for l in legs if l["type"] == "access"), None)
            p0 = acc["label"] if acc else parent(rides[0]["from_stop"])
            r0 = rides[0]
            if acc:
                # RAPTOR boards at the first reachable stop of the train (e.g. 86 St, a long walk back).
                # Board it instead at whichever nearby station lets you leave home latest.
                best = (r0["dep"] - access[p0]["sec"], r0["from_stop"], r0["dep"], p0)
                for s, a, d in trip_by_id[r0["trip"]]["seq"]:
                    if s == r0["to_stop"]:
                        break
                    pp, dep = parent(s), d or a
                    if pp in access and dep and dep - access[pp]["sec"] > best[0]:
                        best = (dep - access[pp]["sec"], s, dep, pp)
                _, r0["from_stop"], r0["dep"], p0 = best
                acc["label"], acc["stop"] = p0, r0["from_stop"]
            leave_by = r0["dep"] - access[p0]["sec"]
            key_ = tuple(l["trip"] for l in rides)
            if key_ in found and found[key_]["leave_by"] >= leave_by:
                continue  # same trains already found with a later (or equal) leave time
            label, out_legs, n = describe(legs, parent(q), egress[parent(q)], S)
            found[key_] = {"leave_by": leave_by, "door": door, "label": label, "legs": out_legs,
                           "rides": n, "start": station_label_long(p0), "walk_to_start": round(access[p0]["walk"] / 60, 1),
                           "walk_from_end": round(egress[parent(q)]["walk"] / 60, 1),
                           "end": station_label(q),
                           "train_id": rides[0]["trip"], "train_route": route_name(rides[0]["route"]),
                           "board_stop": rides[0]["from_stop"], "estimated": False}
        t0 += S.step
    opts = [o for o in found.values() if o["leave_by"] >= now - 180]
    # keep options that aren't beaten on all of: leave later, arrive earlier, fewer trains
    keep = []
    for o in opts:
        dominated = any(x is not o and x["leave_by"] >= o["leave_by"] and x["door"] <= o["door"]
                        and x["rides"] <= o["rides"] and
                        (x["leave_by"], -x["door"], -x["rides"]) != (o["leave_by"], -o["door"], -o["rides"])
                        for x in opts)
        if not dominated:
            keep.append(o)
    keep.sort(key=lambda o: (o["leave_by"], o["door"]))
    walk = None
    if walk_only is not None:
        walk = {"minutes": round(walk_only / 60), "door": now + walk_only}
    return {"options": keep[:15], "walk": walk,
            "access": {station_label_long(p): round(a["walk"] / 60, 1) for p, a in access.items()},
            "egress": {station_label_long(p): round(e["walk"] / 60, 1) for p, e in egress.items()}}


# --------------------------------------------------------------------------- on the train

def stop_point(s, a):
    st = STATIONS.get(parent(s))
    return {"id": s, "name": station_label(s), "arr": a, "lat": st[1] if st else None, "lng": st[2] if st else None}


def ride_decisions(trips, train_id, dst_egress, S, now=None, board=None):
    """
    You're on train `train_id` (or will board it at stop `board`). For each upcoming stop after
    where you are: the best door time if you get off there (and then walk out, or catch something
    else). Returns options sorted by door time, plus the train's stops for the timeline and map.
    """
    now = now or time.time()
    prep(trips)
    train = next((t for t in trips if t["id"] == train_id), None)
    if not train:
        return None
    seq = train["seq"]
    bi = next((i for i, x in enumerate(seq) if x[0] == board), None) if board else None
    # Not on it yet: stops before where you get on (e.g. its terminal) aren't choices.
    upcoming = [(s, a, d) for i, (s, a, d) in enumerate(seq) if d >= now - 30 and (bi is None or i > bi)]
    opts = []
    for s, a, d in upcoming:
        results, rpar, apar = raptor(trips, S, dst_egress, arr1={s: (a, train_id)})
        if not results:
            continue
        k, (door, q, _) = min(results.items(), key=lambda kv: (round(kv[1][0] / 30), kv[0]))
        legs = reconstruct(k, q, rpar, apar)
        nxt = next((l for l in legs if l["type"] == "ride"), None)
        walk = next((l for l in legs if l["type"] == "transfer"), None)
        if nxt and route_name(nxt["route"]) == route_name(train["route"]):
            continue  # "get off and wait for the next train on the same line" is never useful
        label, out_legs, n = describe(legs, parent(q), dst_egress[parent(q)], S)
        opts.append({"alight": s, "alight_name": station_label(s), "alight_arr": a, "door": door,
                     "next_trip": nxt["trip"] if nxt else None,
                     "next_route": route_name(nxt["route"]) if nxt else None,
                     "next_dep": nxt["dep"] if nxt else None,
                     "next_board": station_label(nxt["from_stop"]) if nxt else None,
                     "next_board_stop": nxt["from_stop"] if nxt else None,
                     "walk_sec": max(0, walk["sec"] - S.margin) if walk else 0,
                     "same_platform": walk is None,
                     "end": station_label(q), "walk_from_end": round(dst_egress[parent(q)]["walk"] / 60, 1),
                     "legs": out_legs, "more_rides": n})
    opts.sort(key=lambda o: (round(o["door"] / 30), o["alight_arr"]))
    nid = next((s for s, a, d in seq if a > now), None)  # where the train is heading now
    stops = [dict(stop_point(s, a), next=s == nid) for s, a, d in seq]
    out = {"train": {"id": train_id, "route": route_name(train["route"]), "stops": stops}, "options": opts}
    if bi is not None and seq[bi][2] > now - 30:
        out["board"] = {"id": seq[bi][0], "name": station_label(seq[bi][0]), "dep": seq[bi][2] or seq[bi][1]}
    return out


def leg_path(trips, leg):
    """Stops of a later ride leg (from where you board to where you get off), for the map/timeline."""
    t = next((t for t in prep(trips) if t["id"] == leg.get("trip")), None)
    if not t:
        return None
    pts, on = [], False
    for s, a, d in t["seq"]:
        on = on or s == leg["from_stop"]
        if on:
            pts.append(stop_point(s, a))
        if s == leg["to_stop"]:
            break
    return {"route": leg["route"], "stops": pts} if pts else None


def candidates_near(trips, lat, lng, now, radius_m=1500):
    """Trains whose next stop is near (lat, lng): ones you might be on right now."""
    prep(trips)
    out = []
    for t in trips:
        up = [(s, a) for s, a, d in t["seq"] if d >= now - 30]
        if len(up) < 2:
            continue
        s, a = up[0]
        st = STATIONS.get(parent(s))
        if not st or a > now + 600:
            continue
        dist = haversine(lat, lng, st[1], st[2])
        if dist <= radius_m:
            out.append({"id": t["id"], "route": route_name(t["route"]), "next": station_label(s), "next_arr": a,
                        "key": station_label(up[-1][0]), "key_arr": up[-1][1], "dist": dist})
    out.sort(key=lambda c: (c["dist"] > 400, c["next_arr"]))
    return out[:12]


# --------------------------------------------------------------------------- station arrival boards
# A "complex" groups stop ids you can transfer between inside the station (from MTA's transfer
# table) plus same-name platforms a few steps apart, e.g. Atlantic Av = R31 + D24 + 235.

def _build_complexes():
    parents = list(STATIONS)
    par = {p: p for p in parents}

    def find(x):
        while par[x] != x:
            par[x] = par[par[x]]
            x = par[x]
        return x

    # union-find: merge stations linked by an MTA transfer, or same name within 200 m
    for k in MTA_TRANSFERS:
        a, b = k.split("|")
        if a != b and a in STATIONS and b in STATIONS:
            par[find(a)] = find(b)
    for i, a in enumerate(parents):
        for b in parents[i + 1:]:
            if STATIONS[a][0] == STATIONS[b][0] and haversine(*STATIONS[a][1:3], *STATIONS[b][1:3]) < 200:
                par[find(a)] = find(b)
    groups = {}
    for p in parents:
        groups.setdefault(find(p), []).append(p)
    cx, of = {}, {}
    for members in groups.values():
        members.sort()
        main = max(members, key=lambda p: (len(STATIONS[p][3]), -len(STATIONS[p][0])))
        cid = members[0]
        names = []
        for p in sorted(members, key=lambda p: -len(STATIONS[p][3])):
            if STATIONS[p][0] not in names:
                names.append(STATIONS[p][0])
        toks = sorted({t for p in members for t in line_tokens(STATIONS[p][3])}, key=lambda t: (not t.isdigit(), t))
        lines = "".join("SI" if t == "SIR" else t for t in toks)
        lat = sum(STATIONS[p][1] for p in members) / len(members)
        lng = sum(STATIONS[p][2] for p in members) / len(members)
        cx[cid] = {"id": cid, "name": STATIONS[main][0], "also": names[1:], "parents": members,
                   "lines": lines, "lat": lat, "lng": lng}
        for p in members:
            of[p] = cid
    return cx, of


COMPLEXES, COMPLEX_OF = _build_complexes()


def _norm(s):
    s = s.lower().replace("-", " ").replace("/", " ").replace(".", "").replace("'", "")
    rep = {"street": "st", "avenue": "av", "ave": "av", "square": "sq", "center": "ctr", "centre": "ctr",
           "boulevard": "blvd", "blv": "blvd", "parkway": "pkwy", "road": "rd", "place": "pl", "plaza": "plz",
           "east": "e", "west": "w", "north": "n", "south": "s", "first": "1", "second": "2", "third": "3"}
    out = []
    for w in s.split():
        w = rep.get(w, w)
        if w[:-2].isdigit() and w[-2:] in ("st", "nd", "rd", "th"):
            w = w[:-2]  # "72nd" -> "72"
        out.append(w)
    return out


def _cx_public(c, lat=None, lng=None):
    d = {k: c[k] for k in ("id", "name", "also", "lines", "lat", "lng")}
    d["line_list"] = line_tokens(c["lines"])
    if lat is not None:
        d["dist_m"] = round(haversine(lat, lng, c["lat"], c["lng"]))
    return d


def station_search(q, lat=None, lng=None, limit=8):
    qt = _norm(q)
    if not qt:
        return []
    hits = []
    for c in COMPLEXES.values():
        toks = set()
        for n in [c["name"]] + c["also"]:
            toks.update(_norm(n))
        line_q = [t for t in qt if len(t) <= 3 and t.upper() in c["lines"] and t not in toks]
        name_q = [t for t in qt if t not in line_q]
        if not all(any(tok == t or (len(t) >= 3 and tok.startswith(t)) for tok in toks) for t in name_q):
            continue
        exact = _norm(c["name"]) == qt
        starts = _norm(c["name"])[:len(name_q)] == name_q
        dist = haversine(lat, lng, c["lat"], c["lng"]) if lat is not None else 0
        hits.append(((len(line_q), not exact, not starts, dist, len(c["name"])), c))
    hits.sort(key=lambda h: h[0])
    return [_cx_public(c, lat, lng) for _, c in hits[:limit]]


def stations_near(lat, lng, n=4):
    ranked = sorted(COMPLEXES.values(), key=lambda c: haversine(lat, lng, c["lat"], c["lng"]))
    return [_cx_public(c, lat, lng) for c in ranked[:n]]


def platform_label(c, stop):
    """Which part of a multi-part station: '2 3 4 5 platform' or the other station name."""
    if len(c["parents"]) == 1:
        return None
    p = STATIONS[parent(stop)]
    same_name = len({STATIONS[q][0] for q in c["parents"]}) == 1
    lines = " ".join(line_tokens(p[3]))
    return f"{lines} platform" if same_name or p[0] == c["name"] else f"{p[0]} ({lines})"


DIR_LABEL = {"N": "Uptown / Bronx / Queens-bound", "S": "Downtown / Brooklyn-bound"}


def arrivals(trips, cid, now, window_min=60, per_dir=12):
    c = COMPLEXES.get(cid)
    if not c:
        return None
    prep(trips)
    plats = {p + d: d for p in c["parents"] for d in ("N", "S")}
    out = {"N": [], "S": []}
    for t in trips:
        seq = t["seq"]
        if not seq:
            continue
        for i, (s, a, d) in enumerate(seq):
            if s in plats and d >= now - 20 and a <= now + window_min * 60:
                if i == len(seq) - 1:
                    break  # train ends here: you can't board it
                term = station_label(seq[-1][0])
                out[plats[s]].append({"route": route_name(t["route"]), "to": term, "arr": a,
                                      "min": max(0, round((a - now) / 60)), "trip": t["id"],
                                      "platform": platform_label(c, s)})
                break
    for d in out:
        out[d].sort(key=lambda x: x["arr"])
        out[d] = out[d][:per_dir]
    # Name the directions by where trains actually go, e.g. "to Forest Hills, Astoria"
    heads = {}
    for d, rows in out.items():
        tos = []
        for r in rows:
            if r["to"] not in tos:
                tos.append(r["to"])
        heads[d] = ("To " + ", ".join(tos[:3])) if tos else DIR_LABEL[d]
    return {"station": _cx_public(c), "dirs": [{"dir": d, "label": heads[d], "hint": DIR_LABEL[d], "trains": out[d]}
                                                for d in ("N", "S")]}


def upcoming_stops(trips, trip_id, cid, now, limit=30):
    """The stops a train makes after station `cid`: name, lines you can switch to there, arrival time."""
    prep(trips)
    t = next((x for x in trips if x["id"] == trip_id), None)
    c = COMPLEXES.get(cid)
    if not t or not c or not t["seq"]:
        return None
    seq = t["seq"]
    start = next((i for i, (s, a, d) in enumerate(seq) if parent(s) in c["parents"] and d >= now - 60), None)
    if start is None:
        return None
    me = route_name(t["route"])
    base = me[0] if len(me) == 2 and me.endswith("X") else me
    stops = []
    for s, a, d in seq[start + 1:start + 1 + limit]:
        cx = COMPLEXES.get(COMPLEX_OF.get(parent(s)))
        lines = [l for l in (line_tokens(cx["lines"]) if cx else []) if l != base]
        stops.append({"name": station_label(s), "cid": cx["id"] if cx else None, "lines": lines,
                      "arr": a, "min": max(0, round((a - now) / 60))})
    return {"route": me, "to": station_label(seq[-1][0]), "dir": seq[start][0][-1], "from": c["name"],
            "dep": seq[start][2], "stops": stops}
