"""
GoWild Scanner API Server.
Serves cached GoWild flight data and triggers background scans.
"""

import asyncio
import json
import logging
from datetime import datetime, timedelta
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pathlib import Path

from cache import FlightCache
from scanner import quick_scan, parallel_scan

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
)
logger = logging.getLogger("gowild.server")

cache = FlightCache()
scan_lock = asyncio.Lock()
active_scans: set[str] = set()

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
    """Get GoWild flights from a departure city.
    Returns cached results. If cache is stale, triggers a background scan."""
    origin = origin.upper()

    today = datetime.now().strftime("%Y-%m-%d")
    tomorrow = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")

    if date and date not in (today, tomorrow):
        raise HTTPException(400, "GoWild is only available for today and tomorrow")

    flights = cache.get_flights(origin, date)

    is_stale = cache.is_stale(origin, date or today)
    if is_stale:
        scan_key = f"{origin}:{date or 'all'}"
        if scan_key not in active_scans:
            asyncio.create_task(_background_scan(origin, date))

    return {
        "origin": origin,
        "date": date,
        "flights": flights,
        "count": len(flights),
        "cached": not is_stale,
        "scanning": f"{origin}:{date or 'all'}" in active_scans,
    }


@app.get("/api/scan")
async def trigger_scan(
    origin: str = Query(..., min_length=3, max_length=3),
    destination: str = Query(..., min_length=3, max_length=3),
    date: str | None = Query(None),
):
    """Trigger a scan for a specific route and return results.
    This is a synchronous endpoint — waits for the scan to complete."""
    origin = origin.upper()
    destination = destination.upper()

    today = datetime.now().strftime("%Y-%m-%d")
    tomorrow = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
    date = date or tomorrow

    if date not in (today, tomorrow):
        raise HTTPException(400, "GoWild is only available for today and tomorrow")

    scan_key = f"{origin}:{destination}:{date}"
    if scan_key in active_scans:
        return {"status": "already_scanning", "key": scan_key}

    try:
        active_scans.add(scan_key)
        logger.info("Starting scan: %s → %s on %s", origin, destination, date)

        flights = await quick_scan(origin, destination, date)
        cache.store_flights(flights)

        return {
            "origin": origin,
            "destination": destination,
            "date": date,
            "flights": flights,
            "count": len(flights),
        }
    except Exception as e:
        logger.error("Scan failed: %s", e)
        raise HTTPException(500, f"Scan failed: {e}")
    finally:
        active_scans.discard(scan_key)


@app.get("/api/scan-all")
async def scan_all_destinations(
    origin: str = Query(..., min_length=3, max_length=3),
    date: str | None = Query(None),
    limit: int = Query(10, ge=1, le=43),
):
    """Scan multiple destinations in parallel from one origin, streaming NDJSON.
    Uses one shared browser with up to 5 concurrent scans for ~5x speed."""
    origin = origin.upper()

    today = datetime.now().strftime("%Y-%m-%d")
    tomorrow = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
    date = date or tomorrow

    if date not in (today, tomorrow):
        raise HTTPException(400, "GoWild is only available for today and tomorrow")

    destinations = [c for c in POPULAR_CITIES[:limit] if c != origin]

    async def generate():
        queue = asyncio.Queue()

        async def on_progress(dest, current, total):
            await queue.put(json.dumps({"type": "scanning", "destination": dest,
                                        "progress": current, "total": total}) + "\n")

        async def on_flights(dest, flights):
            cache.store_flights(flights)
            await queue.put(json.dumps({"type": "flights", "destination": dest,
                                        "flights": flights,
                                        "count": len(flights)}) + "\n")

        yield json.dumps({"type": "start", "origin": origin, "date": date,
                          "total_destinations": len(destinations)}) + "\n"

        scan_task = asyncio.create_task(
            parallel_scan(origin, destinations, date, concurrency=5,
                          on_progress=on_progress, on_flights=on_flights)
        )

        while not scan_task.done():
            try:
                msg = await asyncio.wait_for(queue.get(), timeout=0.5)
                yield msg
            except asyncio.TimeoutError:
                continue

        while not queue.empty():
            yield await queue.get()

        all_flights = scan_task.result()
        yield json.dumps({"type": "done", "total_flights": len(all_flights)}) + "\n"

    return StreamingResponse(generate(), media_type="application/x-ndjson")


@app.get("/api/cities")
async def get_cities():
    """Get list of popular Frontier cities for the city picker."""
    return {"cities": POPULAR_CITIES}


@app.get("/api/status")
async def get_status():
    """Get scanner status and cached origins."""
    origins = cache.get_all_origins()
    return {
        "active_scans": list(active_scans),
        "cached_origins": origins,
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


async def _background_scan(origin: str, date: str | None = None):
    """Run a scan in the background for popular destinations from origin."""
    today = datetime.now().strftime("%Y-%m-%d")
    tomorrow = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
    dates = [date] if date else [today, tomorrow]

    top_destinations = [c for c in POPULAR_CITIES[:15] if c != origin]

    for d in dates:
        for dest in top_destinations:
            scan_key = f"{origin}:{dest}:{d}"
            if scan_key in active_scans:
                continue
            try:
                active_scans.add(scan_key)
                flights = await quick_scan(origin, dest, d)
                cache.store_flights(flights)
            except Exception as e:
                logger.error("Background scan %s→%s failed: %s", origin, dest, e)
            finally:
                active_scans.discard(scan_key)

            await asyncio.sleep(2)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
