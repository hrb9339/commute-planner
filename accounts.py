"""
User accounts: email/password or Google sign-in, long-lived session cookies, saved places and trips.
Postgres via DATABASE_URL (Neon in production), else local SQLite (users.db).
"""
import json
import os
import re
import threading
import time
from collections import defaultdict, deque
from datetime import timedelta
from pathlib import Path

from flask import Blueprint, jsonify, redirect, request, session
from sqlalchemy import Column, Float, Integer, MetaData, String, Table, Text, create_engine, delete, insert, inspect, select, text, update
from werkzeug.security import check_password_hash, generate_password_hash

import router

bp = Blueprint("accounts", __name__)
md = MetaData()
users = Table(
    "users", md,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("email", String(254), unique=True, nullable=False),
    Column("name", String(80)),
    Column("pw_hash", String(255)),          # None for Google-only accounts
    Column("google_sub", String(64), unique=True),
    Column("home", Text),                    # JSON {text, name, lat, lng[, pinned]}
    Column("work", Text),                    # same shape as home
    Column("state", Text),                   # JSON {tabs: [...], prefs: {order, names}}
    Column("sv", Integer, default=0),        # session version: bumping it signs out every device
    Column("created", Float),
)
engine = None
DUMMY_HASH = generate_password_hash("not a real password")  # keeps "no such user" as slow as a wrong password
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def db_url():
    u = os.environ.get("DATABASE_URL", "")
    if not u:
        return "sqlite:///" + str(Path(__file__).parent / "users.db")
    for old in ("postgres://", "postgresql://"):  # SQLAlchemy wants the psycopg (v3) driver named
        if u.startswith(old):
            return "postgresql+psycopg://" + u[len(old):]
    return u


def init(app):
    """Connect the database and configure sessions. On Render, refuse to start without DATABASE_URL and SECRET_KEY."""
    global engine
    on_render = bool(os.environ.get("RENDER"))
    missing = [k for k in ("DATABASE_URL", "SECRET_KEY") if not os.environ.get(k)]
    if on_render and missing:
        raise RuntimeError(f"Set {', '.join(missing)} in Render's Environment settings.")
    engine = create_engine(db_url(), pool_pre_ping=True, pool_recycle=280)  # Neon closes idle connections
    md.create_all(engine)
    # tables made before a column existed: add it (create_all only makes missing tables)
    have = {c["name"] for c in inspect(engine).get_columns("users")}
    with engine.begin() as cx:
        for col in ("work",):
            if col not in have:
                cx.execute(text(f"ALTER TABLE users ADD COLUMN {col} TEXT"))
    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY") or os.urandom(32),
        SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=on_render,
        PERMANENT_SESSION_LIFETIME=timedelta(days=400),  # the longest browsers allow; renewed on each visit
    )
    app.register_blueprint(bp)


# ---------------------------------------------------------------- rate limits (in memory, per worker)
_hits, _hits_lock = defaultdict(deque), threading.Lock()


def limited(key, n, per_sec):
    """True if `key` already did `n` things in the last `per_sec` seconds (else counts this one)."""
    now = time.time()
    with _hits_lock:
        q = _hits[key]
        while q and q[0] < now - per_sec:
            q.popleft()
        if len(q) >= n:
            return True
        q.append(now)
        return False


def ip():
    return request.remote_addr or "?"  # real client address (ProxyFix is on in server.py)


def too_many():
    return jsonify({"error": "Too many tries. Wait a few minutes and try again."}), 429


# ---------------------------------------------------------------- users
_user_cache = {}  # uid -> (row dict, time): saves a database trip on every API call


def get_user(uid, fresh=False):
    c = _user_cache.get(uid)
    if c and not fresh and time.time() - c[1] < 30:
        return c[0]
    with engine.connect() as cx:
        row = cx.execute(select(users).where(users.c.id == uid)).mappings().first()
    row = dict(row) if row else None
    _user_cache[uid] = (row, time.time())
    return row


def save_user(uid, **vals):
    with engine.begin() as cx:
        cx.execute(update(users).where(users.c.id == uid).values(**vals))
    _user_cache.pop(uid, None)


def find_user(**where):
    (k, v), = where.items()
    with engine.connect() as cx:
        row = cx.execute(select(users).where(users.c[k] == v)).mappings().first()
    return dict(row) if row else None


def create_user(**vals):
    with engine.begin() as cx:
        res = cx.execute(insert(users).values(created=time.time(), sv=0, **vals))
        return res.inserted_primary_key[0]


def allowed(email):
    """ALLOWED_EMAILS (comma-separated) makes the app private to those accounts; unset means open sign-up."""
    allow = {e.strip().lower() for e in os.environ.get("ALLOWED_EMAILS", "").split(",") if e.strip()}
    return not allow or str(email or "").lower() in allow


PRIVATE = "This app is private."


def current_user():
    """The signed-in user, or None. A session from before a password change (older sv) no longer counts."""
    uid = session.get("uid")
    if not uid:
        return None
    u = get_user(uid)
    if not u or (u["sv"] or 0) != session.get("sv") or not allowed(u["email"]):
        return None
    return u


def sign_in(u):
    session.clear()
    session.permanent = True
    session.update(uid=u["id"], sv=u["sv"] or 0)


def public(u):
    home = json.loads(u["home"]) if u["home"] else None
    work = json.loads(u["work"]) if u.get("work") else None
    return {"email": u["email"], "name": u["name"] or u["email"].split("@")[0], "home": home, "work": work,
            "has_password": bool(u["pw_hash"]), "google": bool(u["google_sub"])}


def state_of(u):
    s = json.loads(u["state"]) if u["state"] else {}
    return {"tabs": s.get("tabs", []), "prefs": s.get("prefs", {"order": [], "names": {}})}


def body():
    return request.get_json(silent=True) or {}


def check_password(pw):
    if not isinstance(pw, str) or len(pw) < 8:
        return "Use at least 8 characters."
    if len(pw) > 128:
        return "That password is too long."
    return None


# ---------------------------------------------------------------- sign in / sign up
@bp.get("/api/auth/config")
def auth_config():
    return jsonify({"google_client_id": os.environ.get("GOOGLE_CLIENT_ID", "")})


@bp.post("/api/auth/signup")
def signup():
    j = body()
    email = str(j.get("email", "")).strip().lower()
    name = str(j.get("name", "")).strip()[:80]
    if limited(("signup", ip()), 5, 3600):
        return too_many()
    if not EMAIL_RE.match(email) or len(email) > 254:
        return jsonify({"error": "Enter a valid email."}), 400
    if not allowed(email):
        return jsonify({"error": PRIVATE}), 403
    err = check_password(j.get("password"))
    if err:
        return jsonify({"error": err}), 400
    if find_user(email=email):
        return jsonify({"error": "There's already an account with that email. Sign in instead."}), 409
    uid = create_user(email=email, name=name or None, pw_hash=generate_password_hash(j["password"]))
    u = get_user(uid, fresh=True)
    sign_in(u)
    return jsonify({"user": public(u), "state": state_of(u)})


@bp.post("/api/auth/login")
def login():
    j = body()
    email = str(j.get("email", "")).strip().lower()
    if limited(("login-ip", ip()), 20, 600) or limited(("login", email), 10, 600):
        return too_many()
    if not allowed(email):
        return jsonify({"error": PRIVATE}), 403
    u = find_user(email=email)
    ok = check_password_hash(u["pw_hash"] if u and u["pw_hash"] else DUMMY_HASH, str(j.get("password", "")))
    if not u or not u["pw_hash"] or not ok:
        msg = "This account uses Google. Tap Continue with Google." if u and not u["pw_hash"] else "Wrong email or password."
        return jsonify({"error": msg}), 401
    sign_in(u)
    return jsonify({"user": public(u), "state": state_of(u)})


def google_user(credential):
    """Check Google's signed ID token and find or create the user. -> (user, None) or (None, error message)."""
    client_id = os.environ.get("GOOGLE_CLIENT_ID", "")
    if not client_id:
        return None, "Google sign-in isn't set up."
    if limited(("google", ip()), 20, 600):
        return None, "Too many tries. Wait a few minutes and try again."
    try:
        from google.oauth2 import id_token
        from google.auth.transport import requests as greq
        info = id_token.verify_oauth2_token(str(credential or ""), greq.Request(), client_id)
    except Exception:
        return None, "Google sign-in failed. Try again."
    if not info.get("email_verified"):
        return None, "Your Google email isn't verified."
    sub, email = info["sub"], info["email"].lower()
    if not allowed(email):
        return None, PRIVATE
    u = find_user(google_sub=sub)
    if not u:
        u = find_user(email=email)
        if u:
            # Google verified the email: drop any unverified password and sign out other devices
            save_user(u["id"], google_sub=sub, pw_hash=None, sv=(u["sv"] or 0) + 1,
                      name=u["name"] or info.get("name"))
        else:
            create_user(email=email, name=info.get("name"), google_sub=sub)
        u = find_user(google_sub=sub)
    return u, None


@bp.post("/api/auth/google")
def google_login():
    u, err = google_user(body().get("credential"))
    if err:
        return jsonify({"error": err}), 401
    sign_in(u)
    return jsonify({"user": public(u), "state": state_of(u)})


@bp.post("/api/auth/google/redirect")
def google_redirect():
    """Google redirect mode (popups fail in iOS home-screen apps); CSRF token must match the cookie."""
    from urllib.parse import quote
    if not request.cookies.get("g_csrf_token") or request.cookies.get("g_csrf_token") != request.form.get("g_csrf_token"):
        return redirect("/?gerr=" + quote("Google sign-in failed. Try again."), 303)
    u, err = google_user(request.form.get("credential"))
    if err:
        return redirect("/?gerr=" + quote(err), 303)
    sign_in(u)
    return redirect("/", 303)


@bp.post("/api/auth/logout")
def logout():
    session.clear()
    return jsonify({"ok": True})


# ---------------------------------------------------------------- your account
def need_user():
    u = current_user()
    if not u:
        return None, (jsonify({"error": "Sign in first."}), 401)
    return u, None


@bp.get("/api/me")
def me():
    u, err = need_user()
    if err:
        return err
    return jsonify({"user": public(u), "state": state_of(u)})


@bp.put("/api/me/state")
def put_state():
    """Tabs (From/To trips) and tab settings, sent whole by the app whenever they change."""
    u, err = need_user()
    if err:
        return err
    j = body()
    tabs = []
    for t in (j.get("tabs") or [])[:40]:
        if not isinstance(t, dict) or not re.fullmatch(r"[a-z0-9]{1,20}", str(t.get("id", ""))):
            continue
        tabs.append({"id": t["id"], "name": str(t.get("name", "Trip"))[:30],
                     "from": str(t.get("from", ""))[:200], "to": str(t.get("to", ""))[:200]})
    p = j.get("prefs") or {}
    order = [str(x)[:30] for x in (p.get("order") or [])[:60]]
    names = {str(k)[:30]: str(v)[:30] for k, v in list((p.get("names") or {}).items())[:10]}
    s = {"tabs": tabs, "prefs": {"order": order, "names": names}}
    save_user(u["id"], state=json.dumps(s))
    return jsonify(s)


@bp.put("/api/me/home")
def put_home():
    return put_place("home")


@bp.put("/api/me/place/<kind>")
def put_place(kind):
    """Save your home or work: an address ({text}) or where you are now ({lat, lng}); empty removes it."""
    if kind not in ("home", "work"):
        return jsonify({"error": "Unknown place."}), 404
    u, err = need_user()
    if err:
        return err
    b = body()
    text_ = str(b.get("text", "")).strip()[:200]
    here = b.get("lat") is not None and b.get("lng") is not None
    if not text_ and not here:
        save_user(u["id"], **{kind: None})
        return jsonify({"home": None, "place": None})
    if limited(("place", u["id"]), 30, 3600):
        return too_many()
    if here:  # "use where I am now": keep the exact point, name it by its street address when Google can
        try:
            lat, lng = float(b["lat"]), float(b["lng"])
        except (TypeError, ValueError):
            return jsonify({"error": "Bad location."}), 400
        if not (40 < lat < 41.2 and -74.5 < lng < -73.4):
            return jsonify({"error": "That location isn't in the NYC area."}), 400
        lat, lng = round(lat, 5), round(lng, 5)
        name = router.reverse_geocode(lat, lng, os.environ.get("GOOGLE_MAPS_API_KEY", "")) or "Pinned location"
        place = {"text": f"{lat},{lng}", "name": name, "lat": lat, "lng": lng, "pinned": True}
    else:
        try:
            g = router.geocode(text_, os.environ.get("GOOGLE_MAPS_API_KEY", ""))
        except Exception as e:
            return jsonify({"error": str(e)}), 400
        place = {"text": text_, "name": g.get("address") or g["name"], "lat": g["lat"], "lng": g["lng"]}
    save_user(u["id"], **{kind: json.dumps(place)})
    return jsonify({"home": place, "place": place})


@bp.put("/api/me/profile")
def put_profile():
    u, err = need_user()
    if err:
        return err
    name = str(body().get("name", "")).strip()[:80]
    save_user(u["id"], name=name or None)
    return jsonify({"user": public(get_user(u["id"], fresh=True))})


@bp.post("/api/me/password")
def change_password():
    """Change (or, for Google accounts, add) a password. Signs out your other devices, not this one."""
    u, err = need_user()
    if err:
        return err
    j = body()
    if limited(("pw", u["id"]), 10, 600):
        return too_many()
    if u["pw_hash"] and not check_password_hash(u["pw_hash"], str(j.get("current", ""))):
        return jsonify({"error": "Your current password isn't right."}), 400
    msg = check_password(j.get("new"))
    if msg:
        return jsonify({"error": msg}), 400
    sv = (u["sv"] or 0) + 1
    save_user(u["id"], pw_hash=generate_password_hash(j["new"]), sv=sv)
    session["sv"] = sv
    return jsonify({"ok": True, "user": public(get_user(u["id"], fresh=True))})


@bp.post("/api/me/delete")
def delete_account():
    """Delete your account for good. Needs your password, or your email typed out for Google-only accounts."""
    u, err = need_user()
    if err:
        return err
    j = body()
    if limited(("del", u["id"]), 10, 600):
        return too_many()
    if u["pw_hash"]:
        if not check_password_hash(u["pw_hash"], str(j.get("password", ""))):
            return jsonify({"error": "That password isn't right."}), 400
    elif str(j.get("password", "")).strip().lower() != u["email"]:
        return jsonify({"error": "Type your email exactly to confirm."}), 400
    with engine.begin() as cx:
        cx.execute(delete(users).where(users.c.id == u["id"]))
    _user_cache.pop(u["id"], None)
    session.clear()
    return jsonify({"ok": True})
