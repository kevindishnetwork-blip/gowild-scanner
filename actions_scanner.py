#!/usr/bin/env python3
"""
GoWild GitHub Actions Scanner — runs on GitHub's free Ubuntu runners.
Replaces the Pi 3 fleet: scans Frontier Airlines for GoWild fares,
then POSTs results to the central Render server.

Usage (in GitHub Actions):
  pip install playwright
  playwright install --with-deps chromium
  python actions_scanner.py

Env vars:
  GOWILD_SERVER   — Render API URL
  GOWILD_WORKER_KEY — shared secret
  SCAN_GROUP      — which origin group to scan (0, 1, or 2)
"""

import asyncio
import json
import os
import re
import logging
import urllib.request
import urllib.error
from datetime import datetime, timedelta, timezone

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
)
logger = logging.getLogger("gowild.actions")

SERVER = os.environ.get("GOWILD_SERVER", "https://gowild-scanner.onrender.com")
WORKER_KEY = os.environ.get("GOWILD_WORKER_KEY", "")
SCAN_GROUP = int(os.environ.get("SCAN_GROUP", "0"))

POPULAR_CITIES = [
    "ATL", "DEN", "DFW", "IAH", "LAX", "LAS", "MCO", "MIA", "ORD",
    "PHX", "SFO", "SEA", "EWR", "BOS", "MSP", "DTW", "PHL", "CLT",
    "SLC", "SAN", "TPA", "AUS", "RDU", "STL", "MCI", "CLE", "PIT",
    "IND", "BNA", "MKE", "OAK", "SMF", "SNA", "ONT", "RSW", "JAX",
    "BUF", "CHS", "SAV", "PBI", "FLL", "CUN", "SJU",
]

ORIGIN_GROUPS = [
    POPULAR_CITIES[:5],   # ATL, DEN, DFW, IAH, LAX
    POPULAR_CITIES[5:10], # LAS, MCO, MIA, ORD, PHX
    POPULAR_CITIES[10:15],# SFO, SEA, EWR, BOS, MSP
]

STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
window.chrome = {runtime: {}, loadTimes: function(){}, csi: function(){}};
"""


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
    payload = json.dumps({
        "flights": flights,
        "worker_id": f"github-actions-g{SCAN_GROUP}",
        "scanned_routes": scanned_routes or [],
    }).encode("utf-8")

    req = urllib.request.Request(
        f"{SERVER}/api/worker/submit",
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
        return True
    except urllib.error.HTTPError as e:
        logger.error("Server rejected: %s %s", e.code, e.read().decode())
        return False
    except Exception as e:
        logger.error("Post failed: %s", e)
        return False


def _count_listed(data):
    """How many flights the page listed for the route, GoWild or not."""
    if not isinstance(data, dict):
        return 0
    return sum(
        len(journey.get("flights") or [])
        for journey in (data.get("journeys") or [])
        if isinstance(journey, dict)
    )


_ONE_STOP = re.compile(r"^1\s+stop\s+([A-Za-z]{3})$", re.IGNORECASE)


def _money(value):
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return 0.0


def _direct_record(journey, flight):
    """One nonstop flight as the page lists it. gowild_fare is None when no GoWild seat is
    on sale for it."""
    legs = flight.get("legs") or []
    first = legs[0] if legs and isinstance(legs[0], dict) else {}
    last = legs[-1] if legs and isinstance(legs[-1], dict) else first
    fare = _money(flight.get("goWildFare")) if flight.get("isGoWildFareEnabled") else 0.0
    return {
        "date": str(journey.get("departureDate") or "")[:10],
        "flight_number": "F9 {}".format(first.get("flightNumber", "")),
        "departure_time": first.get("departureDateFormatted", ""),
        "arrival_time": last.get("arrivalDateFormatted", ""),
        "departure_utc": first.get("departureDateUtc", ""),
        "duration": flight.get("duration", ""),
        "gowild_fare": fare if fare > 0 else None,
        "standard_fare": _money(flight.get("standardFare")),
        "seats": flight.get("goWildFareSeatsRemaining"),
    }


def _nonstop_seen(data, origin="", dest=""):
    """What the page shows about nonstop flying, on any fare: how many nonstop flights it
    lists for the route itself ("nonstop") and what each one is ("direct"), and each city
    pair it shows being flown nonstop ("legs"). A trip with one stop in PHX is two nonstop
    flights: the origin to PHX, and PHX on to the destination."""
    nonstop, legs, direct = 0, set(), []
    for journey in ((data.get("journeys") or []) if isinstance(data, dict) else []):
        if not isinstance(journey, dict):
            continue
        start = str(journey.get("departureStation") or origin).strip().upper()
        end = str(journey.get("arrivalStation") or dest).strip().upper()
        for flight in (journey.get("flights") or []):
            if not isinstance(flight, dict):
                continue
            stops = flight.get("stopCount")
            text = str(flight.get("stopsText") or "").strip()
            if stops == 0 or (stops is None and text.lower() == "nonstop"):
                nonstop += 1
                legs.add((start, end))
                direct.append(_direct_record(journey, flight))
            elif stops in (1, None):
                via = _ONE_STOP.match(text)
                if via:
                    legs.add((start, via.group(1).upper()))
                    legs.add((via.group(1).upper(), end))
    return {"nonstop": nonstop, "direct": direct,
            "legs": sorted([a, b] for a, b in legs if len(a) == 3 and len(b) == 3 and a != b)}


async def scan_route(page, origin, dest, date_str):
    """Search one route and return its GoWild flights (empty when there are none,
    or when the search did not work)."""
    _status, flights, _listed = await scan_route_detailed(page, origin, dest, date_str)
    return flights


async def scan_route_detailed(page, origin, dest, date_str, seen=None):
    """Search one route. Returns (status, gowild_flights, flights_listed).

    status is "ok", "blocked" (Frontier's bot check turned the search away),
    "noform" (the search form was not on the page), "nodata" or "error".

    Pass a dict as `seen` to also get what a search that worked showed about nonstop
    flying (see _nonstop_seen): it is filled in with "nonstop", "direct" and "legs"."""
    try:
        if "www.flyfrontier.com" not in page.url:
            logger.info("Loading homepage...")
            await page.goto(
                "https://www.flyfrontier.com/",
                wait_until="domcontentloaded",
                timeout=30000,
            )
            await page.wait_for_timeout(2000)

        logger.info("%s->%s on %s ...", origin, dest, date_str)

        parts = date_str.split("-")
        form_date = "{}/{}/{}".format(parts[1], parts[2], parts[0])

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
            logger.warning("%s->%s failed: %s", origin, dest, nav_result)
            return "noform", [], 0

        try:
            await page.wait_for_url("**/Flight/Select*", timeout=30000)
        except Exception:
            cur = page.url
            if "Flight/Select" in cur:
                pass
            elif "Flight/Redirect" in cur or "geo.captcha" in cur:
                logger.warning("%s->%s DataDome blocked — resetting", origin, dest)
                await page.goto(
                    "https://www.flyfrontier.com/",
                    wait_until="domcontentloaded",
                    timeout=30000,
                )
                await page.wait_for_timeout(2000)
                return "blocked", [], 0
            else:
                logger.warning("%s->%s ended at: %s", origin, dest, cur)
                await page.goto(
                    "https://www.flyfrontier.com/",
                    wait_until="domcontentloaded",
                    timeout=30000,
                )
                return "error", [], 0

        try:
            await page.wait_for_function("!!window.FlightData", timeout=20000)
        except Exception:
            await page.wait_for_timeout(3000)

        raw = await page.evaluate("window.FlightData || ''")
        if not raw:
            logger.warning("%s->%s no FlightData", origin, dest)
            await page.goto(
                "https://www.flyfrontier.com/",
                wait_until="domcontentloaded",
                timeout=30000,
            )
            return "nodata", [], 0

        parsed = _parse_flight_data(raw)
        if not parsed:
            await page.goto(
                "https://www.flyfrontier.com/",
                wait_until="domcontentloaded",
                timeout=30000,
            )
            return "nodata", [], 0

        flights = _extract_gowild_flights(parsed)
        logger.info("%s->%s: %d GoWild flights found", origin, dest, len(flights))
        if seen is not None:
            seen.update(_nonstop_seen(parsed, origin, dest))

        await page.goto(
            "https://www.flyfrontier.com/",
            wait_until="domcontentloaded",
            timeout=30000,
        )
        await page.wait_for_timeout(1000)

        return "ok", flights, _count_listed(parsed)

    except Exception as e:
        logger.error("%s->%s error: %s", origin, dest, e)
        try:
            await page.goto(
                "https://www.flyfrontier.com/",
                wait_until="domcontentloaded",
                timeout=15000,
            )
        except Exception:
            pass
        return "error", [], 0


# The browser setup below is shared with local_scanner.py, which runs the same
# searches on a schedule from the PC that hosts the server.

async def launch_browser(pw):
    return await pw.chromium.launch(
        headless=True,
        executable_path=os.environ.get("GOWILD_CHROMIUM") or None,   # None: the one Playwright brings
        args=[
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-sync",
            "--disable-translate",
            "--no-first-run",
            "--disable-blink-features=AutomationControlled",
        ],
    )


async def new_scan_context(browser):
    return await browser.new_context(
        user_agent=(
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        viewport={"width": 1280, "height": 720},
    )


async def new_scan_page(ctx):
    page = await ctx.new_page()
    await page.add_init_script(STEALTH_JS)
    await page.route("**/*.{png,jpg,jpeg,gif,svg,woff,woff2,ttf,eot}", lambda r: r.abort())
    await page.route("**/fullstory*", lambda r: r.abort())
    await page.route("**/tiktok*", lambda r: r.abort())
    await page.route("**/facebook*", lambda r: r.abort())
    await page.route("**/clicktripz*", lambda r: r.abort())
    await page.route("**/noibu*", lambda r: r.abort())
    await page.route("**/wisepops*", lambda r: r.abort())
    return page


async def run_scan():
    from playwright.async_api import async_playwright

    origins = ORIGIN_GROUPS[SCAN_GROUP] if SCAN_GROUP < len(ORIGIN_GROUPS) else ORIGIN_GROUPS[0]
    tomorrow = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
    dates = [tomorrow]

    logger.info("=== GitHub Actions Scanner (group %d) ===", SCAN_GROUP)
    logger.info("Origins: %s", origins)
    logger.info("Dates: %s", dates)

    pw = await async_playwright().start()
    browser = await launch_browser(pw)

    try:
        ctx = await new_scan_context(browser)
        page = await new_scan_page(ctx)

        total_flights = 0
        total_routes = 0

        for date_str in dates:
            for origin in origins:
                top_dests = [c for c in POPULAR_CITIES if c != origin][:10]
                batch_flights = []
                scanned_routes = []
                consecutive_blocks = 0

                for dest in top_dests:
                    flights = await scan_route(page, origin, dest, date_str)
                    batch_flights.extend(flights)
                    scanned_routes.append({
                        "origin": origin,
                        "destination": dest,
                        "date": date_str,
                    })
                    total_routes += 1

                    if not flights:
                        consecutive_blocks += 1
                    else:
                        consecutive_blocks = 0

                    if consecutive_blocks >= 3:
                        logger.warning(
                            "%s: 3 consecutive empty results — DataDome likely blocking, skipping remaining destinations",
                            origin,
                        )
                        break

                total_flights += len(batch_flights)
                _post_flights(batch_flights, scanned_routes=scanned_routes)
                logger.info(
                    "Batch %s/%s: %d flights from %d routes",
                    origin, date_str, len(batch_flights), len(scanned_routes),
                )

        await ctx.close()
        logger.info("=== Done: %d flights from %d routes ===", total_flights, total_routes)

    finally:
        await browser.close()
        await pw.stop()


if __name__ == "__main__":
    if not WORKER_KEY:
        print("ERROR: Set GOWILD_WORKER_KEY environment variable")
        exit(1)
    asyncio.run(run_scan())
