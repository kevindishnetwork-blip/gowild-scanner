"""
GoWild Scanner API Server.
Serves cached GoWild flight data and triggers background scans.
"""

import json
import logging
import os
import secrets
from datetime import datetime, timedelta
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

    if not flights:
        return {"status": "ok", "stored": 0}

    cache.store_flights(flights)
    logger.info("Worker %s submitted %d flights", worker_id, len(flights))

    return {"status": "ok", "stored": len(flights), "worker": worker_id}


@app.get("/api/worker/assignments")
async def worker_assignments(
    worker_id: str = Query(...),
    x_worker_key: str = Header(None),
):
    """Tell a Pi Zero worker which routes to scan next.
    Returns origins + destinations with stale or missing cache."""
    _check_worker_key(x_worker_key or "")

    today = datetime.now().strftime("%Y-%m-%d")
    tomorrow = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")

    stale_routes = []
    for origin in POPULAR_CITIES[:15]:
        for date in [today, tomorrow]:
            if cache.is_stale(origin, date, max_age_minutes=CACHE_TTL):
                dests = [c for c in POPULAR_CITIES if c != origin]
                stale_routes.append({"origin": origin, "date": date, "destinations": dests})

    return {
        "worker_id": worker_id,
        "routes": stale_routes[:5],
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
        "server_time": datetime.utcnow().isoformat() + "Z",
    }


@app.get("/health")
async def health():
    return {"status": "ok", "timestamp": datetime.utcnow().isoformat() + "Z"}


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


@app.get("/")
async def serve_frontend():
    """Serve the frontend HTML from the static directory."""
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
