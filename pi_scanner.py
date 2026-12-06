#!/usr/bin/env python3
"""
GoWild Pi Scanner — runs on Raspberry Pi 3/4/5 (or Zero 2W).
Scans Frontier Airlines for GoWild fares using system Chromium,
then POSTs results to the central Render server.

Setup on Pi 3:
  sudo apt update && sudo apt install -y chromium-browser python3-pip python3-venv
  python3 -m venv ~/gowild/venv
  ~/gowild/venv/bin/pip install playwright
  ~/gowild/venv/bin/playwright install --with-deps chromium || true  # OK if fails, uses system chromium

  # Set env vars in ~/.gowild.env:
  GOWILD_SERVER=https://gowild-scanner.onrender.com
  GOWILD_WORKER_KEY=your-secret-key-here
  GOWILD_WORKER_ID=pi-kitchen

  # Run:
  cd ~/gowild && source venv/bin/activate && set -a && source .gowild.env && set +a && python3 pi_scanner.py

  # Crontab (every 10 minutes):
  */10 * * * * cd /home/pi/gowild && ./run.sh >> /home/pi/gowild/scan.log 2>&1
"""

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import logging
import urllib.request
import urllib.error
from datetime import datetime, timedelta

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
)
logger = logging.getLogger("gowild.pi")

SERVER = os.environ.get("GOWILD_SERVER", "https://gowild-scanner.onrender.com")
WORKER_KEY = os.environ.get("GOWILD_WORKER_KEY", "")
WORKER_ID = os.environ.get("GOWILD_WORKER_ID", "pi-unknown")
if WORKER_ID == "pi-unknown" and hasattr(os, "uname"):
    WORKER_ID = f"pi-{os.uname().nodename}"

# Pi 3 has 1GB RAM — run 2 tabs at once; Pi 4+ can do 3
CONCURRENCY = int(os.environ.get("GOWILD_CONCURRENCY", "2"))

POPULAR_CITIES = [
    "ATL", "DEN", "DFW", "IAH", "LAX", "LAS", "MCO", "MIA", "ORD",
    "PHX", "SFO", "SEA", "EWR", "BOS", "MSP", "DTW", "PHL", "CLT",
    "SLC", "SAN", "TPA", "AUS", "RDU", "STL", "MCI", "CLE", "PIT",
    "IND", "BNA", "MKE", "OAK", "SMF", "SNA", "ONT", "RSW", "JAX",
    "BUF", "CHS", "SAV", "PBI", "FLL", "CUN", "SJU",
]


def _find_system_chromium():
    """Find the system Chromium binary (pre-installed on Raspberry Pi OS)."""
    for name in ["chromium-browser", "chromium", "google-chrome", "google-chrome-stable"]:
        path = shutil.which(name)
        if path:
            return path
    # Common Raspberry Pi OS paths
    for path in ["/usr/bin/chromium-browser", "/usr/bin/chromium", "/snap/bin/chromium"]:
        if os.path.isfile(path):
            return path
    return None


def _decode_html_entities(s):
    return (
        s.replace("&quot;", '"')
        .replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&#39;", "'")
    )


def _fix_flight_data_json(raw):
    return re.sub(
        r'"otpData":"(\[.*?\])"',
        lambda m: '"otpData":' + json.dumps(m.group(1)),
        raw,
    )


def _parse_flight_data(raw_html_encoded):
    try:
        decoded = _decode_html_entities(raw_html_encoded)
        fixed = _fix_flight_data_json(decoded)
        return json.loads(fixed)
    except Exception as e:
        logger.error("Parse error: %s", e)
        return None


def _extract_gowild_flights(data):
    results = []
    for journey in data.get("journeys", []):
        origin = journey.get("departureStation", "")
        dest = journey.get("arrivalStation", "")
        date = journey.get("departureDate", "")

        for flight in journey.get("flights", []):
            if not flight.get("isGoWildFareEnabled"):
                continue
            gw_fare = flight.get("goWildFare", -1)
            if gw_fare <= 0:
                continue

            legs = flight.get("legs", [])
            first_leg = legs[0] if legs else {}
            last_leg = legs[-1] if legs else first_leg

            results.append({
                "origin": origin,
                "destination": dest,
                "date": date[:10] if date else "",
                "flight_number": "F9 {}".format(first_leg.get("flightNumber", "")),
                "carrier": first_leg.get("carrierCode", "F9"),
                "departure_time": first_leg.get("departureDateFormatted", ""),
                "arrival_time": last_leg.get("arrivalDateFormatted", ""),
                "departure_utc": first_leg.get("departureDateUtc", ""),
                "arrival_utc": last_leg.get("arrivalDateUtc", ""),
                "duration": flight.get("duration", ""),
                "stops": flight.get("stopCount", 0),
                "stops_text": flight.get("stopsText", "Nonstop"),
                "gowild_fare": round(gw_fare, 2),
                "standard_fare": round(flight.get("standardFare", 0), 2),
                "economy_fare": round(flight.get("economyFare", 0), 2),
                "seats_remaining": flight.get("goWildFareSeatsRemaining"),
                "is_next_day": flight.get("isNextDayArrival", False),
                "scanned_at": datetime.utcnow().isoformat() + "Z",
            })
    return results


def _post_flights(flights):
    """POST flight results to the central server."""
    if not flights:
        return

    payload = json.dumps({
        "flights": flights,
        "worker_id": WORKER_ID,
    }).encode("utf-8")

    req = urllib.request.Request(
        "{}/api/worker/submit".format(SERVER),
        data=payload,
        headers={
            "Content-Type": "application/json",
            "X-Worker-Key": WORKER_KEY,
        },
        method="POST",
    )
    try:
        resp = urllib.request.urlopen(req, timeout=30)
        result = json.loads(resp.read())
        logger.info("Posted %d flights -> server: %s", len(flights), result)
    except urllib.error.HTTPError as e:
        logger.error("Server rejected: %s %s", e.code, e.read().decode())
    except Exception as e:
        logger.error("Post failed: %s", e)


def _get_assignments():
    """Ask the server which routes to scan."""
    req = urllib.request.Request(
        "{}/api/worker/assignments?worker_id={}".format(SERVER, WORKER_ID),
        headers={"X-Worker-Key": WORKER_KEY},
    )
    try:
        resp = urllib.request.urlopen(req, timeout=30)
        data = json.loads(resp.read())
        return data.get("routes", [])
    except Exception as e:
        logger.warning("Can't get assignments: %s", e)
        return []


async def scan_route(browser, storage_state, origin, dest, date_str):
    """Scan one route using pre-established cookies.
    Blocks images/fonts/CSS to save RAM on Pi Zero (512MB)."""
    context = None
    try:
        context = await browser.new_context(
            storage_state=storage_state,
            user_agent=(
                "Mozilla/5.0 (X11; Linux armv7l) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1280, "height": 720},
        )
        page = await context.new_page()

        # Block heavy resources — we only need the JS that sets FlightData
        await page.route("**/*.{png,jpg,jpeg,gif,svg,woff,woff2,ttf,eot,css}", lambda route: route.abort())
        await page.route("**/google*", lambda route: route.abort())
        await page.route("**/facebook*", lambda route: route.abort())
        await page.route("**/clicktripz*", lambda route: route.abort())
        await page.route("**/clarip*", lambda route: route.abort())

        url = (
            "https://booking.flyfrontier.com/Flight/Select"
            "?o1={}&d1={}&dd1={}&ADT=1&mon=true&promo=".format(origin, dest, date_str)
        )
        await page.goto(url, wait_until="domcontentloaded")

        try:
            await page.wait_for_function("!!window.FlightData", timeout=25000)
        except Exception:
            await page.wait_for_timeout(8000)

        if "booking.flyfrontier.com/Flight/Select" not in page.url:
            return []

        raw = await page.evaluate("window.FlightData || ''")
        if not raw:
            return []

        parsed = _parse_flight_data(raw)
        if not parsed:
            return []

        flights = _extract_gowild_flights(parsed)
        logger.info("%s->%s %s: %d GoWild flights", origin, dest, date_str, len(flights))
        return flights

    except Exception as e:
        logger.error("%s->%s failed: %s", origin, dest, e)
        return []
    finally:
        if context:
            try:
                await context.close()
            except Exception:
                pass


async def run_scan_cycle():
    """One full scan cycle: establish session, scan routes, post results."""
    from playwright.async_api import async_playwright

    # Find system Chromium (pre-installed on Raspberry Pi OS)
    system_chromium = _find_system_chromium()

    # Get assignments from server
    assignments = _get_assignments()
    if not assignments:
        today = datetime.now().strftime("%Y-%m-%d")
        tomorrow = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
        assignments = [
            {"origin": "DEN", "date": tomorrow, "destinations": POPULAR_CITIES[:8]},
            {"origin": "ATL", "date": tomorrow, "destinations": POPULAR_CITIES[:8]},
        ]

    pw = await async_playwright().start()

    # Try Playwright's own Chromium first; fall back to system Chromium
    launch_args = {
        "headless": True,
        "args": [
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--single-process",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-sync",
            "--disable-translate",
            "--no-first-run",
            "--disable-features=site-per-process",  # saves ~50MB on Pi Zero
            "--js-flags=--max-old-space-size=256",
        ],
    }
    if system_chromium:
        launch_args["executable_path"] = system_chromium
        logger.info("Using system Chromium: %s", system_chromium)

    try:
        browser = await pw.chromium.launch(**launch_args)
    except Exception as e:
        logger.error("Failed to launch browser: %s", e)
        if not system_chromium:
            logger.error("No system Chromium found. Install it: sudo apt install chromium-browser")
        await pw.stop()
        return

    try:
        # Establish session once
        logger.info("Establishing Frontier session...")
        setup_ctx = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (X11; Linux armv7l) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1280, "height": 720},
        )
        setup_page = await setup_ctx.new_page()
        await setup_page.route("**/*.{png,jpg,jpeg,gif,svg,woff,woff2,ttf,eot,css}", lambda r: r.abort())
        await setup_page.route("**/google*", lambda r: r.abort())
        await setup_page.route("**/facebook*", lambda r: r.abort())
        await setup_page.goto("https://www.flyfrontier.com/", wait_until="domcontentloaded")
        await setup_page.wait_for_timeout(4000)
        storage_state = await setup_ctx.storage_state()
        await setup_page.close()
        await setup_ctx.close()
        logger.info("Session established")

        all_flights = []
        sem = asyncio.Semaphore(CONCURRENCY)

        for assignment in assignments:
            origin = assignment["origin"]
            date_str = assignment["date"]
            dests = [d for d in assignment.get("destinations", []) if d != origin]

            logger.info("Scanning %s on %s (%d destinations, concurrency=%d)",
                        origin, date_str, len(dests), CONCURRENCY)

            async def scan_one(d):
                async with sem:
                    return await scan_route(browser, storage_state, origin, d, date_str)

            results = await asyncio.gather(*[scan_one(d) for d in dests])
            batch_flights = [f for flights in results for f in flights]
            all_flights.extend(batch_flights)

            if batch_flights:
                _post_flights(batch_flights)
                logger.info("Batch for %s: %d flights posted", origin, len(batch_flights))
            else:
                logger.info("Batch for %s: no GoWild flights found", origin)

        logger.info("Scan cycle complete: %d total flights from %d assignments",
                     len(all_flights), len(assignments))

    finally:
        await browser.close()
        await pw.stop()


if __name__ == "__main__":
    if not WORKER_KEY:
        print("ERROR: Set GOWILD_WORKER_KEY environment variable")
        print("  export GOWILD_WORKER_KEY='your-secret-key'")
        sys.exit(1)

    logger.info("GoWild Pi Scanner starting (worker: %s, concurrency: %d)", WORKER_ID, CONCURRENCY)
    logger.info("Server: %s", SERVER)
    asyncio.run(run_scan_cycle())
    logger.info("Done")
