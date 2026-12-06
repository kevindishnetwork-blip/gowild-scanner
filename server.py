"""
GoWild Scanner API Server.
Serves cached GoWild flight data and triggers background scans.
"""

import hashlib
import json
import logging
import os
import secrets
from datetime import datetime, timedelta, timezone
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query, Header, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pathlib import Path

from cache import FlightCache

WORKER_KEY = os.environ.get("GOWILD_WORKER_KEY", "")
CACHE_TTL = int(os.environ.get("GOWILD_CACHE_TTL", "30"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
)
logger = logging.getLogger("gowild.server")

cache = FlightCache()


def _check_worker_key(key: str):
    if not WORKER_KEY:
        raise HTTPException(403, "Worker API not configured — set GOWILD_WORKER_KEY env var")
    if not secrets.compare_digest(key, WORKER_KEY):
        raise HTTPException(401, "Invalid worker key")

POPULAR_CITIES = [
    "ATL", "DEN", "DFW", "IAH", "LAX", "LAS", "MCO", "MIA", "ORD",
    "PHX", "SFO", "SEA", "EWR", "BOS", "MSP", "DTW", "PHL", "CLT",
    "SLC", "SAN", "TPA", "AUS", "RDU", "STL", "MCI", "CLE", "PIT",
    "IND", "BNA", "MKE", "OAK", "SMF", "SNA", "ONT", "RSW", "JAX",
    "BUF", "CHS", "SAV", "PBI", "FLL", "CUN", "SJU",
]


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("GoWild Scanner API starting up")
    cache.cleanup()
    yield
    logger.info("GoWild Scanner API shutting down")


app = FastAPI(
    title="GoWild Scanner API",
    description="Find Frontier Airlines GoWild pass flights",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/api/flights")
async def get_flights(
    origin: str = Query(..., min_length=3, max_length=3, description="3-letter airport code"),
    date: str | None = Query(None, description="Date in YYYY-MM-DD format"),
):
    """Get GoWild flights from a departure city. Returns cached results from Pi Zero workers."""
    origin = origin.upper()

    today = datetime.now().strftime("%Y-%m-%d")
    tomorrow = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")

    if date and date not in (today, tomorrow):
        raise HTTPException(400, "GoWild is only available for today and tomorrow")

    flights = cache.get_flights(origin, date, max_age_minutes=CACHE_TTL)
    is_stale = cache.is_stale(origin, date or today, max_age_minutes=CACHE_TTL)

    return {
        "origin": origin,
        "date": date,
        "flights": flights,
        "count": len(flights),
        "cached": not is_stale,
    }


@app.get("/api/scan-all")
async def scan_all_cached(
    origin: str = Query(..., min_length=3, max_length=3),
    date: str | None = Query(None),
    limit: int = Query(43, ge=1, le=43),
):
    """Return all cached flights from an origin. Instant — no browser needed.
    Pi Zero workers keep the cache fresh in the background."""
    origin = origin.upper()

    today = datetime.now().strftime("%Y-%m-%d")
    tomorrow = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
    date = date or tomorrow

    if date not in (today, tomorrow):
        raise HTTPException(400, "GoWild is only available for today and tomorrow")

    flights = cache.get_flights(origin, date, max_age_minutes=CACHE_TTL)
    is_stale = cache.is_stale(origin, date, max_age_minutes=CACHE_TTL)

    return {
        "origin": origin,
        "date": date,
        "flights": flights,
        "count": len(flights),
        "fresh": not is_stale,
        "cache_ttl_minutes": CACHE_TTL,
    }


# ── Worker API (Pi Zero scanners POST results here) ──────────────────

@app.post("/api/worker/submit")
async def worker_submit(request: Request, x_worker_key: str = Header(None)):
    """Pi Zero workers POST scanned flight data here.
    Body: {"flights": [...], "worker_id": "pi-kitchen"}"""
    _check_worker_key(x_worker_key or "")

    body = await request.json()
    flights = body.get("flights", [])
    worker_id = body.get("worker_id", "unknown")
    scanned_routes = body.get("scanned_routes", [])

    cache.store_flights(flights, scanned_routes=scanned_routes)
    logger.info("Worker %s submitted %d flights (%d routes scanned)", worker_id, len(flights), len(scanned_routes))

    return {"status": "ok", "stored": len(flights), "worker": worker_id}


@app.get("/api/worker/assignments")
async def worker_assignments(
    worker_id: str = Query(...),
    max_dests: int = Query(10, ge=1, le=43),
    x_worker_key: str = Header(None),
):
    """Tell a Pi worker which routes to scan next.
    Each worker gets 1 stale origin-date with a small slice of destinations.
    With 70+ Pi Zeros each getting ~10 destinations, full coverage happens fast."""
    _check_worker_key(x_worker_key or "")

    today = datetime.now().strftime("%Y-%m-%d")
    tomorrow = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")

    # Collect all stale origin-date combos
    stale = []
    for origin in POPULAR_CITIES[:15]:
        for date in [today, tomorrow]:
            if cache.is_stale(origin, date, max_age_minutes=CACHE_TTL):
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
        "cache_ttl_minutes": CACHE_TTL,
    }


@app.get("/api/worker/status")
async def worker_status(x_worker_key: str = Header(None)):
    """Check which origins have fresh data."""
    _check_worker_key(x_worker_key or "")

    today = datetime.now().strftime("%Y-%m-%d")
    tomorrow = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")

    coverage = {}
    for origin in POPULAR_CITIES[:15]:
        fresh_today = not cache.is_stale(origin, today, max_age_minutes=CACHE_TTL)
        fresh_tomorrow = not cache.is_stale(origin, tomorrow, max_age_minutes=CACHE_TTL)
        flights_today = len(cache.get_flights(origin, today, max_age_minutes=CACHE_TTL))
        flights_tomorrow = len(cache.get_flights(origin, tomorrow, max_age_minutes=CACHE_TTL))
        coverage[origin] = {
            "today": {"fresh": fresh_today, "flights": flights_today},
            "tomorrow": {"fresh": fresh_tomorrow, "flights": flights_tomorrow},
        }

    return {"coverage": coverage, "cache_ttl_minutes": CACHE_TTL}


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
        "worker_key_set": bool(WORKER_KEY),
        "cache_ttl_minutes": CACHE_TTL,
        "server_time": datetime.now(tz=timezone.utc).isoformat(),
    }


@app.get("/health")
async def health():
    return {"status": "ok", "timestamp": datetime.now(tz=timezone.utc).isoformat()}


@app.get("/sw.js")
async def serve_service_worker():
    """Serve the service worker from root scope."""
    sw_path = Path(__file__).parent / "static" / "sw.js"
    if sw_path.exists():
        from starlette.responses import Response
        return Response(
            sw_path.read_text(encoding="utf-8"),
            media_type="application/javascript",
            headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
        )
    raise HTTPException(404, "Service worker not found")


app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")


@app.get("/landing")
async def serve_landing():
    landing_path = Path(__file__).parent / "static" / "landing.html"
    if landing_path.exists():
        return HTMLResponse(
            landing_path.read_text(encoding="utf-8"),
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )
    raise HTTPException(404, "Landing page not found")


@app.get("/")
async def serve_frontend():
    index_path = Path(__file__).parent / "static" / "index.html"
    if index_path.exists():
        return HTMLResponse(
            index_path.read_text(encoding="utf-8"),
            headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
        )
    return HTMLResponse("<h1>GoWild Scanner</h1><p>Place index.html in static/ folder</p>")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
