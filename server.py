"""
GoWild Scanner API server.
Serves the app, the cached GoWild flights, the scanner worker API and the back office.

Started with GOWILD_MIRROR=1 it is a "public copy" instead: the app and the flight list it
is handed, with no back office and no scanner API (see config.mirror_mode).
"""

import asyncio
import csv
import hashlib
import io
import logging
import os
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException, Query, Header, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

import config
from backoffice import APP_CITIES, AdminAuth, AuthError, BackOffice, RateLimiter, iso
from cache import FlightCache

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
)
logger = logging.getLogger("gowild.server")

STATIC = Path(__file__).parent / "static"
STARTED_AT = datetime.now(tz=timezone.utc)
COOKIE = "gw_admin"

_env_ttl = os.environ.get("GOWILD_CACHE_TTL")
MIRROR = config.mirror_mode()   # True on a public copy
cache = FlightCache()
office = BackOffice(cache, default_max_age=int(_env_ttl) if _env_ttl else None, mirror=MIRROR)
auth = AdminAuth()
limiter = RateLimiter()

# When this server is open to the public through Tailscale Funnel (GOWILD_PRIVATE=tailscale),
# the back office and the scanners' API stay private: they answer only to requests that
# Tailscale vouches for as a person on your own network, or that are made on this machine.
# Everyone else is told "not found". This relies on the server listening on 127.0.0.1 only,
# so the one way in from outside is Tailscale's proxy, which strips these headers from
# whatever a visitor sends and sets them itself.
PRIVATE_MODE = os.environ.get("GOWILD_PRIVATE", "").strip().lower()
PRIVATE_LOGINS = frozenset(
    x.strip().lower() for x in os.environ.get("GOWILD_PRIVATE_LOGINS", "").split(",") if x.strip())
PRIVATE_PATHS = ("/admin", "/api/admin", "/api/worker", "/static/admin")
# The one private path a machine with no person behind it may reach: a backup checking in.
# It has to show a key of its own, and that key opens nothing else here.
STANDBY_PATH = "/api/worker/standby"


def private_request_allowed(headers) -> bool:
    """May this request use the private paths? `headers` is the request's headers."""
    if headers.get("tailscale-funnel-request"):
        return False                  # came in through the public door
    if not headers.get("x-forwarded-for"):
        return True                   # made on this machine itself, not through the proxy
    login = (headers.get("tailscale-user-login") or "").strip().lower()
    if not login:
        return False                  # the public, or a tagged device with no person behind it
    return not PRIVATE_LOGINS or login in PRIVATE_LOGINS

POPULAR_CITIES = [
    "ATL", "DEN", "DFW", "IAH", "LAX", "LAS", "MCO", "MIA", "ORD",
    "PHX", "SFO", "SEA", "EWR", "BOS", "MSP", "DTW", "PHL", "CLT",
    "SLC", "SAN", "TPA", "AUS", "RDU", "STL", "MCI", "CLE", "PIT",
    "IND", "BNA", "MKE", "OAK", "SMF", "SNA", "ONT", "RSW", "JAX",
    "BUF", "CHS", "SAV", "PBI", "FLL", "CUN", "SJU",
]


def _check_worker_key(key: str):
    if not key or not secrets.compare_digest(key.encode(), config.worker_key().encode()):
        raise HTTPException(401, "Invalid worker key")


def _day(offset: int = 0) -> str:
    return office.day(offset)


def _check_date(date: str | None):
    """Accept the days around today, so a phone in another time zone is never turned away.
    Days the scanner has not covered simply come back empty."""
    if date is None:
        return
    try:
        datetime.strptime(date, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(400, "Date must look like 2026-12-13")
    if not _day(-1) <= date <= _day(2):
        raise HTTPException(400, "GoWild is only available for today and tomorrow")


def _max_age() -> int:
    return office.settings()["max_age_minutes"]


def _max_fare() -> float | None:
    """The highest fare the app shows (None: show every GoWild flight)."""
    return office.fare_cap()


_APP_CITY_SET = frozenset(APP_CITIES)


def _count_lookup(request: Request, origin: str, auto: int):
    """Count a lookup someone asked for. The app's own background refreshes pass auto=1.
    Only the app's own cities are counted, and only so many an hour from one address,
    so nobody can fill the database by hammering this."""
    if auto or origin not in _APP_CITY_SET:
        return
    if not (limiter.allow(f"lookup:{_client_ip(request)}", 2000, 3600)
            and limiter.allow("lookup:*", 30000, 3600)):
        return
    try:
        office.record_lookup(origin, request.headers.get("x-gw-device"))
    except Exception:
        logger.exception("Could not count the lookup")


async def _housekeeping():
    while True:
        try:
            await asyncio.to_thread(cache.cleanup, 24, office.day(-1))
            await asyncio.to_thread(office.prune)
        except Exception:
            logger.exception("Housekeeping failed")
        await asyncio.sleep(3600)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("GoWild Scanner API starting up")
    if MIRROR:
        logger.info("This is a public copy: the app and the flight list only, no back office. %s",
                    "It takes the list from the carrier whose key fingerprint it holds."
                    if config.mirror_key_hash() else
                    "NO carrier key fingerprint was found, so nothing can hand it a flight list.")
    elif auth.setup_code():
        logger.info("Back office password not set yet. The setup code is in %s", config.SETUP_CODE_PATH)
    task = asyncio.create_task(_housekeeping())
    yield
    task.cancel()
    logger.info("GoWild Scanner API shutting down")


app = FastAPI(
    title="GoWild Scanner API",
    description="Find Frontier Airlines GoWild pass flights",
    version="1.1.0",
    lifespan=lifespan,
    docs_url=None, redoc_url=None, openapi_url=None,   # no public list of every address in here
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


_LOST_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>GoWild Scanner</title><style>
body { margin: 0; min-height: 90vh; display: flex; flex-direction: column; align-items: center; justify-content: center;
       gap: 16px; font-family: system-ui, sans-serif; color: #1A2E22; background: #FAFCFB; text-align: center; padding: 0 24px; }
h1 { font-size: 24px; margin: 0; }
a { background: #1B7A3D; color: #fff; padding: 14px 28px; border-radius: 12px; font-weight: 700; text-decoration: none; }
</style></head><body><h1>That page isn&rsquo;t here</h1><a href="/">Open GoWild Scanner</a></body></html>"""


def not_found(request: Request) -> Response:
    """The answer for an address that is not here: a way back to the app for a person, a short
    note for a program. Private addresses get exactly the same, so nobody can tell them apart."""
    if (request.method in ("GET", "HEAD") and not request.scope["path"].startswith("/api/")
            and "text/html" in request.headers.get("accept", "")):
        return HTMLResponse(_LOST_PAGE, status_code=404)
    return JSONResponse({"detail": "Not Found"}, status_code=404)


@app.exception_handler(404)
async def lost(request: Request, exc: Exception):
    detail = getattr(exc, "detail", "Not Found")
    return not_found(request) if detail == "Not Found" else JSONResponse({"detail": detail}, status_code=404)


@app.middleware("http")
async def keep_private_paths_private(request: Request, call_next):
    path = request.scope["path"]
    if MIRROR:                               # a public copy has no back office and takes no scanners
        hidden = path.startswith(PRIVATE_PATHS)
    elif path.startswith("/api/mirror"):     # and only a public copy is fed this way
        hidden = True
    else:
        hidden = (PRIVATE_MODE == "tailscale" and path.startswith(PRIVATE_PATHS)
                  and not private_request_allowed(request.headers)
                  and not (path == STANDBY_PATH and not request.headers.get("tailscale-funnel-request")))
    if hidden:
        return not_found(request)
    return await call_next(request)


# ── Flights (what the app reads) ───────────────────────────────────────────

@app.get("/api/flights")
def get_flights(
    request: Request,
    origin: str = Query(..., pattern="^[A-Za-z]{3}$", description="3-letter airport code"),
    date: str | None = Query(None, description="Date in YYYY-MM-DD format"),
    auto: int = Query(0),
):
    """Get GoWild flights from a departure city, from what the scanners have stored."""
    origin = origin.upper()
    _check_date(date)
    max_age = _max_age()
    flights = cache.get_flights(origin, date, max_age_minutes=max_age, max_fare=_max_fare())
    is_stale = cache.is_stale(origin, date or _day(), max_age_minutes=max_age)
    _count_lookup(request, origin, auto)

    return {
        "origin": origin,
        "date": date,
        "flights": flights,
        "count": len(flights),
        "cached": not is_stale,
    }


_cities_memo: tuple[int, dict] = (0, {})


def _cities_now() -> dict[str, dict[str, int]]:
    """The app's cities that have flights to show, with how many on each day, so the app can
    point there from a city that has none. Worked out at most every 15 seconds."""
    global _cities_memo
    stamp = int(time.time() // 15)
    if _cities_memo[0] != stamp:
        found = cache.cities_with_flights([_day(n) for n in (-1, 0, 1, 2)], _max_age(), _max_fare())
        _cities_memo = (stamp, {code: days for code, days in found.items() if code in _APP_CITY_SET})
    return _cities_memo[1]


@app.get("/api/scan-all")
def scan_all_cached(
    request: Request,
    origin: str = Query(..., pattern="^[A-Za-z]{3}$"),
    date: str | None = Query(None),
    limit: int = Query(43, ge=1, le=200),
    auto: int = Query(0),
):
    """Return all stored flights from an origin. Instant: the scanners keep it fresh
    in the background."""
    origin = origin.upper()
    date = date or _day(1)
    _check_date(date)
    max_age = _max_age()
    flights = cache.get_flights(origin, date, max_age_minutes=max_age, max_fare=_max_fare())
    is_stale = cache.is_stale(origin, date, max_age_minutes=max_age)
    _count_lookup(request, origin, auto)
    try:   # a lookup puts the city at the front of the scanner's line; say so if one is at work
        rechecking = office.rechecking(origin)
    except Exception:
        rechecking = False

    return {
        "origin": origin,
        "date": date,
        "flights": flights,
        "count": len(flights),
        "fresh": not is_stale,
        "cache_ttl_minutes": max_age,
        "checked": cache.scan_summary(origin, date),
        "rechecking": rechecking,
        "cities": _cities_now(),
    }


@app.get("/api/config")
def app_config():
    """What the app needs to know about supporting it."""
    s = office.settings()
    return {
        "donate_url": s["donate_url"],
        "donate_amount": s["donate_amount"],
        "donate_prompt": bool(s["donate_prompt"] and s["donate_url"]),
    }


@app.get("/api/scorecard")
def scorecard():
    """The score card the landing page shows: of the nonstop flights checked for today and
    tomorrow, how many have a GoWild seat the app shows, and a few real fares."""
    return office.scorecard()


@app.post("/api/event")
def app_event(request: Request, body: dict = Body(...)):
    """The app reports that the support pop-up was shown or used. Counts only."""
    if limiter.allow(f"event:{_client_ip(request)}", 60, 60):
        office.record_event(str(body.get("kind", "")))
    return Response(status_code=204)


# ── Worker API (scanners report here) ──────────────────────────────────────

@app.post("/api/worker/next")
def worker_next(body: dict = Body(...), x_worker_key: str = Header(None)):
    """The scanner on this machine asks what to search next."""
    _check_worker_key(x_worker_key or "")
    return office.next_batch(
        str(body.get("worker_id", "unknown")),
        int(body.get("capacity") or 1),
        allow_guess=bool(body.get("markets_failed")),
    )


@app.post("/api/worker/report")
def worker_report(body: dict = Body(...), x_worker_key: str = Header(None)):
    """...and reports what each search found."""
    _check_worker_key(x_worker_key or "")
    worker_id = str(body.get("worker_id", "unknown"))
    result = office.record_results(worker_id, body.get("results") or [], body.get("seconds"))
    logger.info("Worker %s reported: %s", worker_id, result)
    return {"status": "ok", **result}


@app.post("/api/worker/markets")
def worker_markets(body: dict = Body(...), x_worker_key: str = Header(None)):
    """The scanner passes on Frontier's public list of routes."""
    _check_worker_key(x_worker_key or "")
    try:
        count = office.set_markets(body.get("markets") or [])
    except ValueError as e:
        raise HTTPException(400, str(e))
    logger.info("Route list updated: %d routes", count)
    return {"status": "ok", "routes": count}


@app.post("/api/worker/export")
def worker_export(body: dict = Body(...), x_worker_key: str = Header(None)):
    """The carrier asks for what has been checked since the change number its public copy
    has reached, to take it there."""
    _check_worker_key(x_worker_key or "")
    return office.mirror_export(body.get("after"), str(body.get("dataset") or ""), body.get("limit"))


@app.post("/api/worker/usage")
def worker_usage(body: dict = Body(...), x_worker_key: str = Header(None)):
    """...and brings back what people did on the public copy, to be counted here."""
    _check_worker_key(x_worker_key or "")
    try:
        added = office.mirror_usage(str(body.get("source") or ""), body.get("usage"), body.get("looking"))
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"status": "ok", **added}


@app.post("/api/mirror/sync")
def mirror_sync(request: Request, body: dict = Body(...), x_mirror_key: str = Header(None)):
    """Public copy only: the carrier hands over the latest flight list and takes back the
    usage counts gathered here. It proves itself with a key this copy knows only the
    fingerprint of. The key also says who it is: home, or one of the backups in line."""
    key = x_mirror_key or ""
    backup = None if config.mirror_key_ok(key) else config.standby_for(key)
    if backup is None and not config.mirror_key_ok(key):
        if not limiter.allow(f"mirror:{_client_ip(request)}", 20, 300):
            raise HTTPException(429, "Too many tries")
        raise HTTPException(401, "Invalid key")
    return office.mirror_apply(body, place=backup[0] if backup else 0)


@app.post("/api/worker/standby")
def worker_standby(request: Request, body: dict = Body(...), x_standby_key: str = Header(None)):
    """A backup on another internet line checks in: it takes a copy of what it needs to
    carry on from here, and hands back what it found while it was covering."""
    backup = config.standby_for(x_standby_key or "")
    if backup is None:
        if not limiter.allow(f"standby:{_client_ip(request)}", 20, 300):
            raise HTTPException(429, "Too many tries")
        raise HTTPException(401, "Invalid key")
    place, name = backup
    return office.standby_sync(name, place, body)


@app.post("/api/worker/submit")
async def worker_submit(request: Request, x_worker_key: str = Header(None)):
    """Older scanners (GitHub Actions, Raspberry Pi) POST scanned flight data here.
    Body: {"flights": [...], "worker_id": "pi-kitchen"}"""
    _check_worker_key(x_worker_key or "")

    body = await request.json()
    flights = body.get("flights", [])
    worker_id = body.get("worker_id", "unknown")
    scanned_routes = body.get("scanned_routes", [])

    cache.store_flights(flights, scanned_routes=scanned_routes)
    office.record_legacy_submit(worker_id, flights, scanned_routes)
    logger.info("Worker %s submitted %d flights (%d routes scanned)", worker_id, len(flights), len(scanned_routes))

    return {"status": "ok", "stored": len(flights), "worker": worker_id}


@app.get("/api/worker/assignments")
async def worker_assignments(
    worker_id: str = Query(...),
    max_dests: int = Query(10, ge=1, le=43),
    x_worker_key: str = Header(None),
):
    """Tell a Pi worker which routes to scan next.
    Each worker gets 1 stale origin-date with a small slice of destinations."""
    _check_worker_key(x_worker_key or "")

    today, tomorrow = _day(), _day(1)
    ttl = office.settings()["all_minutes"]

    # Collect all stale origin-date combos
    stale = []
    for origin in POPULAR_CITIES[:15]:
        for date in [today, tomorrow]:
            if cache.is_stale(origin, date, max_age_minutes=ttl):
                stale.append((origin, date))

    if not stale:
        return {"worker_id": worker_id, "routes": [], "message": "all fresh"}

    def _stable_hash(s: str) -> int:
        return int(hashlib.md5(s.encode()).hexdigest(), 16)

    # Use stable hash of worker_id to pick which combo this Pi handles
    idx = _stable_hash(worker_id) % len(stale)
    origin, date = stale[idx]

    # Slice destinations so each Pi gets a chunk, not all 42
    all_dests = [c for c in POPULAR_CITIES if c != origin]
    dest_offset = (_stable_hash(worker_id + date) % max(1, len(all_dests) // max_dests)) * max_dests
    dest_slice = all_dests[dest_offset:dest_offset + max_dests]
    if not dest_slice:
        dest_slice = all_dests[:max_dests]

    return {
        "worker_id": worker_id,
        "routes": [{"origin": origin, "date": date, "destinations": dest_slice}],
        "total_stale": len(stale),
        "cache_ttl_minutes": ttl,
    }


@app.get("/api/worker/status")
async def worker_status(x_worker_key: str = Header(None)):
    """Check which origins have fresh data."""
    _check_worker_key(x_worker_key or "")

    today, tomorrow = _day(), _day(1)
    ttl = _max_age()
    fare = _max_fare()

    coverage = {}
    for origin in POPULAR_CITIES[:15]:
        fresh_today = not cache.is_stale(origin, today, max_age_minutes=ttl)
        fresh_tomorrow = not cache.is_stale(origin, tomorrow, max_age_minutes=ttl)
        flights_today = len(cache.get_flights(origin, today, max_age_minutes=ttl, max_fare=fare))
        flights_tomorrow = len(cache.get_flights(origin, tomorrow, max_age_minutes=ttl, max_fare=fare))
        coverage[origin] = {
            "today": {"fresh": fresh_today, "flights": flights_today},
            "tomorrow": {"fresh": fresh_tomorrow, "flights": flights_tomorrow},
        }

    return {"coverage": coverage, "cache_ttl_minutes": ttl}


@app.get("/api/cities")
async def get_cities():
    """Get list of popular Frontier cities for the city picker."""
    return {"cities": POPULAR_CITIES}


@app.get("/api/status")
async def get_status():
    """Get scanner status and cached origins."""
    origins = cache.get_all_origins()
    return {
        "cached_origins": origins,
        "worker_key_set": True,
        "cache_ttl_minutes": _max_age(),
        "server_time": datetime.now(tz=timezone.utc).isoformat(),
    }


@app.api_route("/health", methods=["GET", "HEAD"])
async def health():
    out = {"status": "ok", "timestamp": datetime.now(tz=timezone.utc).isoformat()}
    if MIRROR:
        out["public_copy"] = await asyncio.to_thread(office.mirror_health)
    return out


# ── Back office ────────────────────────────────────────────────────────────

def _client_ip(request: Request) -> str:
    host = request.client.host if request.client else "unknown"
    if MIRROR:   # a public copy sits behind its host's proxy, which is the only way in to it
        for name in ("cf-connecting-ip", "true-client-ip"):
            value = (request.headers.get(name) or "").strip()
            if value:
                return value[:60]
        first = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        return first[:60] or host
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded and host in ("127.0.0.1", "::1"):  # behind a proxy on this machine
        return forwarded.split(",")[-1].strip()
    return host


def _is_https(request: Request) -> bool:
    return request.headers.get("x-forwarded-proto", request.url.scheme) == "https"


def _signed_in(request: Request) -> bool:
    return auth.check_token(request.cookies.get(COOKIE))


def _require_admin(request: Request, write: bool = False):
    # Changes must carry a header a page on another site cannot add.
    if write and request.headers.get("x-gw-admin") != "1":
        raise HTTPException(400, "Missing X-GW-Admin header")
    if not _signed_in(request):
        raise HTTPException(401, "Sign in first")


def _start_session(request: Request) -> JSONResponse:
    response = JSONResponse({"ok": True})
    response.set_cookie(
        COOKIE, auth.make_token(), max_age=auth.SESSION_DAYS * 86400,
        httponly=True, samesite="strict", secure=_is_https(request), path="/",
    )
    return response


def _throttle(request: Request, what: str):
    ip = _client_ip(request)
    if not (limiter.allow(f"{what}:{ip}", 8, 900) and limiter.allow(f"{what}:*", 60, 900)):
        raise HTTPException(429, "Too many tries. Wait 15 minutes and try again.")
    return ip


@app.get("/api/admin/session")
def admin_session(request: Request):
    setup_needed = not auth.configured()
    if setup_needed:
        auth.setup_code()  # make sure the code file is there to be found
    return {
        "setup_needed": setup_needed,
        "signed_in": _signed_in(request),
        "min_password": auth.MIN_PASSWORD,
    }


@app.post("/api/admin/setup")
def admin_setup(request: Request, body: dict = Body(...)):
    if request.headers.get("x-gw-admin") != "1":
        raise HTTPException(400, "Missing X-GW-Admin header")
    ip = _throttle(request, "setup")
    try:
        auth.create_password(str(body.get("code", "")), str(body.get("password", "")))
    except AuthError as e:
        raise HTTPException(400, str(e))
    office.log("sign-in", f"Back office password created from {ip}")
    return _start_session(request)


@app.post("/api/admin/login")
def admin_login(request: Request, body: dict = Body(...)):
    if request.headers.get("x-gw-admin") != "1":
        raise HTTPException(400, "Missing X-GW-Admin header")
    ip = _throttle(request, "login")
    if not auth.configured():
        raise HTTPException(409, "No password has been set yet.")
    if not auth.check_password(str(body.get("password", ""))):
        office.log("sign-in", f"Wrong password from {ip}")
        raise HTTPException(401, "That password is not right.")
    office.log("sign-in", f"Signed in from {ip}")
    return _start_session(request)


@app.post("/api/admin/logout")
def admin_logout(request: Request):
    auth.sign_out(request.cookies.get(COOKIE))
    response = JSONResponse({"ok": True})
    response.delete_cookie(COOKIE, path="/")
    return response


@app.post("/api/admin/password")
def admin_password(request: Request, body: dict = Body(...)):
    _require_admin(request, write=True)
    _throttle(request, "password")
    try:
        auth.change_password(str(body.get("current", "")), str(body.get("new", "")))
    except AuthError as e:
        raise HTTPException(400, str(e))
    office.log("sign-in", "Password changed")
    return _start_session(request)  # the old session stopped working with the old password


@app.get("/api/admin/state")
def admin_state(request: Request):
    """Everything the back office page shows, in one go."""
    _require_admin(request)
    return {
        "usage": office.usage(),
        "donations": office.donations(),
        "scanner": office.scanner_view(),
        "public_copy": office.public_copy_view(),
        "settings": office.settings(),
        "activity": office.activity(),
        "server": {
            "now": iso(office.now()),
            "started_at": iso(STARTED_AT),
            "data_dir": str(config.DATA_DIR),
            "password_managed_by_env": auth.managed_by_env(),
        },
    }


@app.post("/api/admin/settings")
def admin_settings(request: Request, body: dict = Body(...)):
    _require_admin(request, write=True)
    try:
        return {"settings": office.update_settings(body)}
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/admin/scanner/resume")
def admin_scanner_resume(request: Request):
    _require_admin(request, write=True)
    office.resume()
    return {"ok": True}


@app.post("/api/admin/donations")
def admin_add_donation(request: Request, body: dict = Body(...)):
    _require_admin(request, write=True)
    try:
        return office.add_donation(
            body.get("amount"), str(body.get("name") or ""), str(body.get("method") or ""),
            str(body.get("note") or ""), str(body.get("day") or "") or None,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/admin/donations/{donation_id}/delete")
def admin_delete_donation(donation_id: int, request: Request):
    _require_admin(request, write=True)
    if not office.delete_donation(donation_id):
        raise HTTPException(404, "That entry is already gone")
    return {"ok": True}


def _csv_cell(value) -> str:
    text = "" if value is None else str(value)
    # Keep a spreadsheet from reading typed text as a formula.
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text


@app.get("/api/admin/export.csv")
def admin_export(request: Request, what: str = Query("donations")):
    _require_admin(request)
    out = io.StringIO()
    writer = csv.writer(out)
    if what == "donations":
        writer.writerow(["date", "amount", "name", "method", "note"])
        for row in office.donations()["rows"]:
            writer.writerow([row["day"], f"{row['amount_cents'] / 100:.2f}", _csv_cell(row["name"]),
                             _csv_cell(row["method"]), _csv_cell(row["note"])])
    elif what == "usage":
        writer.writerow(["date", "lookups", "people"])
        for row in office.usage()["days"]:
            writer.writerow([row["day"], row["lookups"], row["people"]])
    else:
        raise HTTPException(400, "what must be donations or usage")
    return Response(out.getvalue(), media_type="text/csv", headers={
        "Content-Disposition": f'attachment; filename="gowild-{what}.csv"',
        "Cache-Control": "no-store",
    })


@app.get("/admin")
def serve_admin():
    return HTMLResponse(
        (STATIC / "admin.html").read_text(encoding="utf-8"),
        headers={
            "Cache-Control": "no-store",
            "X-Robots-Tag": "noindex, nofollow",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": (
                "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
            ),
        },
    )


# ── Pages ──────────────────────────────────────────────────────────────────

@app.get("/sw.js")
async def serve_service_worker():
    """Serve the service worker from root scope."""
    sw_path = STATIC / "sw.js"
    if sw_path.exists():
        return Response(
            sw_path.read_text(encoding="utf-8"),
            media_type="application/javascript",
            headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
        )
    raise HTTPException(404, "Service worker not found")


app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.api_route("/landing", methods=["GET", "HEAD"])
async def serve_landing():
    landing_path = STATIC / "landing.html"
    if landing_path.exists():
        return HTMLResponse(
            landing_path.read_text(encoding="utf-8"),
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )
    raise HTTPException(404, "Landing page not found")


@app.api_route("/favicon.ico", methods=["GET", "HEAD"])
async def favicon():
    return FileResponse(STATIC / "icon-192.png", media_type="image/png")


@app.api_route("/", methods=["GET", "HEAD"])     # link previews and uptime checks ask with HEAD
async def serve_frontend():
    index_path = STATIC / "index.html"
    if index_path.exists():
        return HTMLResponse(
            index_path.read_text(encoding="utf-8"),
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )
    return HTMLResponse("<h1>GoWild Scanner</h1><p>Place index.html in static/ folder</p>")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
