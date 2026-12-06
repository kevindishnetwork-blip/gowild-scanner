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
from datetime import datetime, timedelta, timezone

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

STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
window.chrome = {runtime: {}, loadTimes: function(){}, csi: function(){}};
Object.defineProperty(navigator, 'platform', {get: () => 'Linux armv7l'});
"""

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
    if not isinstance(data, dict):
        return results
    for journey in (data.get("journeys") or []):
        if not isinstance(journey, dict):
            continue
        origin = journey.get("departureStation", "")
        dest = journey.get("arrivalStation", "")
        date = journey.get("departureDate", "")

        for flight in (journey.get("flights") or []):
            if not isinstance(flight, dict):
                continue
            if not flight.get("isGoWildFareEnabled"):
                continue
            gw_fare = flight.get("goWildFare", -1)
            if gw_fare <= 0:
                continue

            legs = flight.get("legs") or []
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
                "scanned_at": datetime.now(tz=timezone.utc).isoformat(),
            })
    return results


def _post_flights(flights, scanned_routes=None):
    """POST flight results to the central server."""
    payload = json.dumps({
        "flights": flights,
        "worker_id": WORKER_ID,
        "scanned_routes": scanned_routes or [],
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



async def scan_route(page, origin, dest, date_str):
    """Scan one route by setting form values and calling the search redirect
    function directly. The homepage must be loaded first so the booking
    engine's JavaScript and DataDome cookies are present."""
    try:
        # Navigate to homepage if not there
        if "www.flyfrontier.com" not in page.url:
            logger.info("Loading homepage...")
            await page.goto(
                "https://www.flyfrontier.com/",
                wait_until="domcontentloaded",
                timeout=30000,
            )
            await page.wait_for_timeout(3000)

        logger.info("%s->%s searching...", origin, dest)

        # Format date as MM/DD/YYYY for the form
        parts = date_str.split("-")
        form_date = "{}/{}/{}".format(parts[1], parts[2], parts[0])

        # Set form values and trigger the real search redirect via JavaScript.
        # This calls the same function the Search button uses, bypassing
        # validation checks (which need jQuery-managed internal state).
        nav_result = await page.evaluate("""(params) => {
            try {
                var o = document.getElementById('origin');
                var d = document.getElementById('destination');
                var dt = document.getElementById('departureDate');
                if (!o || !d || !dt) return 'NO_FORM';
                o.value = params.origin;
                d.value = params.dest;
                dt.value = params.date;
                var ow = document.getElementById('rboneway');
                if (ow) ow.checked = true;
                // Call the redirect function directly
                if (typeof FlightLibrary !== 'undefined' &&
                    FlightLibrary.ControlBindings &&
                    FlightLibrary.ControlBindings.BookAFlight &&
                    FlightLibrary.ControlBindings.BookAFlight.Bind_SearchIBERedirect) {
                    FlightLibrary.ControlBindings.BookAFlight.Bind_SearchIBERedirect();
                    return 'REDIRECTING';
                }
                return 'NO_FLIGHTLIB';
            } catch(e) {
                return 'ERROR: ' + e.message;
            }
        }""", {"origin": origin, "dest": dest, "date": form_date})

        if nav_result != "REDIRECTING":
            logger.warning("%s->%s search failed: %s", origin, dest, nav_result)
            return []

        # Wait for navigation to booking page (Pi 3 is slow, give it time)
        try:
            await page.wait_for_url("**/Flight/Select*", timeout=45000)
        except Exception:
            cur = page.url
            if "Flight/Select" in cur:
                logger.info("%s->%s page loaded (after timeout)", origin, dest)
            elif "Flight/Redirect" in cur:
                logger.warning("%s->%s DataDome blocked", origin, dest)
                await page.goto(
                    "https://www.flyfrontier.com/",
                    wait_until="domcontentloaded",
                    timeout=30000,
                )
                await page.wait_for_timeout(1500)
                return []
            else:
                logger.warning("%s->%s ended at: %s", origin, dest, cur)
                await page.goto(
                    "https://www.flyfrontier.com/",
                    wait_until="domcontentloaded",
                    timeout=30000,
                )
                await page.wait_for_timeout(1500)
                return []

        # Wait for flight data
        try:
            await page.wait_for_function("!!window.FlightData", timeout=30000)
        except Exception:
            await page.wait_for_timeout(5000)

        raw = await page.evaluate("window.FlightData || ''")
        if not raw:
            logger.warning("%s->%s no FlightData on page", origin, dest)
            await page.goto(
                "https://www.flyfrontier.com/",
                wait_until="domcontentloaded",
                timeout=30000,
            )
            return []

        parsed = _parse_flight_data(raw)
        if not parsed:
            await page.goto(
                "https://www.flyfrontier.com/",
                wait_until="domcontentloaded",
                timeout=30000,
            )
            return []

        try:
            flights = _extract_gowild_flights(parsed)
        except Exception as ex:
            logger.error("%s->%s extract error: %s", origin, dest, ex)
            flights = []
        logger.info("%s->%s %s: %d GoWild flights", origin, dest, date_str, len(flights))

        # Navigate back to homepage for next search
        await page.goto(
            "https://www.flyfrontier.com/",
            wait_until="domcontentloaded",
            timeout=30000,
        )
        await page.wait_for_timeout(1500)

        return flights

    except Exception as e:
        logger.error("%s->%s failed: %s", origin, dest, e)
        try:
            await page.goto(
                "https://www.flyfrontier.com/",
                wait_until="domcontentloaded",
                timeout=15000,
            )
        except Exception:
            pass
        return []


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
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-sync",
            "--disable-translate",
            "--no-first-run",
            "--js-flags=--max-old-space-size=256",
            "--disable-blink-features=AutomationControlled",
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
        all_flights = []

        # Single persistent context — homepage navigation happens per-route
        scan_ctx = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (X11; Linux armv7l) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1280, "height": 720},
        )
        scan_page = await scan_ctx.new_page()
        await scan_page.add_init_script(STEALTH_JS)
        await scan_page.route("**/*.{png,jpg,jpeg,gif,svg,woff,woff2,ttf,eot}", lambda r: r.abort())
        await scan_page.route("**/fullstory*", lambda r: r.abort())
        await scan_page.route("**/tiktok*", lambda r: r.abort())
        await scan_page.route("**/facebook*", lambda r: r.abort())
        await scan_page.route("**/clicktripz*", lambda r: r.abort())
        await scan_page.route("**/noibu*", lambda r: r.abort())
        await scan_page.route("**/wisepops*", lambda r: r.abort())

        for assignment in assignments:
            origin = assignment["origin"]
            date_str = assignment["date"]
            dests = [d for d in assignment.get("destinations", []) if d != origin]

            logger.info("Scanning %s on %s (%d destinations)",
                        origin, date_str, len(dests))

            batch_flights = []
            scanned_routes = []
            for d in dests:
                flights = await scan_route(scan_page, origin, d, date_str)
                batch_flights.extend(flights)
                scanned_routes.append({"origin": origin, "destination": d, "date": date_str})
                await scan_page.wait_for_timeout(1000)

            all_flights.extend(batch_flights)

            _post_flights(batch_flights, scanned_routes=scanned_routes)
            logger.info("Batch for %s: %d flights posted (%d routes scanned)",
                        origin, len(batch_flights), len(scanned_routes))

        await scan_ctx.close()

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
