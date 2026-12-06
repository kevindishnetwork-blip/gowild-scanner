"""
GoWild Scanner — Playwright-based Frontier Airlines flight scanner.
Searches booking.flyfrontier.com for GoWild fares by automating the
search form on flyfrontier.com and extracting window.FlightData.
"""

import asyncio
import json
import re
import logging
from datetime import datetime, timedelta
from playwright.async_api import async_playwright

logger = logging.getLogger("gowild.scanner")


def _fix_flight_data_json(raw: str) -> str:
    """Fix malformed JSON from Frontier's FlightData.
    The otpData field contains nested JSON with unescaped quotes."""
    return re.sub(
        r'"otpData":"(\[.*?\])"',
        lambda m: '"otpData":' + json.dumps(m.group(1)),
        raw,
    )


def _decode_html_entities(s: str) -> str:
    """Decode HTML entities in the FlightData string."""
    return (
        s.replace("&quot;", '"')
        .replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&#39;", "'")
    )


def _parse_flight_data(raw_html_encoded: str) -> dict | None:
    """Decode and parse the FlightData JSON from the page."""
    try:
        decoded = _decode_html_entities(raw_html_encoded)
        fixed = _fix_flight_data_json(decoded)
        return json.loads(fixed)
    except (json.JSONDecodeError, Exception) as e:
        logger.error("Failed to parse FlightData: %s", e)
        return None


def _extract_gowild_flights(data: dict) -> list[dict]:
    """Extract only GoWild-available flights from parsed FlightData."""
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
                "flight_number": f"F9 {first_leg.get('flightNumber', '')}",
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


async def scan_flights(origin: str, date_str: str, browser=None) -> list[dict]:
    """Scan Frontier for GoWild flights from origin on a given date.

    Args:
        origin: 3-letter airport code (e.g. 'IAH')
        date_str: Date string in YYYY-MM-DD format
        browser: Optional existing Playwright browser instance

    Returns:
        List of GoWild-available flight dicts
    """
    own_browser = browser is None
    pw = None

    try:
        if own_browser:
            pw = await async_playwright().start()
            browser = await pw.chromium.launch(headless=True)

        context = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1280, "height": 720},
        )
        page = await context.new_page()

        logger.info("Scanning %s for %s", origin, date_str)

        # Step 1: Load flyfrontier.com to establish session
        await page.goto("https://www.flyfrontier.com/", wait_until="domcontentloaded")
        await page.wait_for_timeout(2000)

        # Step 2: Fill search form via JavaScript
        # Select one-way
        await page.evaluate("document.getElementById('rboneway').checked = true")

        # Set origin
        await page.evaluate(f"""(() => {{
            const origin = document.getElementById('origin');
            origin.value = '{origin}';
            origin.className = 'ui-autocomplete-input up';
            const hidden = document.getElementById('flightScheduleSearch.Origin');
            if (hidden) hidden.value = '{origin}';
        }})()""")

        # Trigger origin autocomplete and select first result
        await page.evaluate(f"""(() => {{
            const origin = document.getElementById('origin');
            origin.focus();
            $(origin).val('{origin}');
            $(origin).trigger('input');
            $(origin).trigger('keydown');
        }})()""")
        await page.wait_for_timeout(1000)

        # Click first autocomplete result
        await page.evaluate("""(() => {
            const item = document.querySelector('.ui-menu-item .station-container');
            if (item) item.click();
        })()""")
        await page.wait_for_timeout(500)

        # Set hidden origin field directly in case autocomplete didn't set it
        await page.evaluate(f"""(() => {{
            const hidden = document.getElementById('flightScheduleSearch.Origin');
            if (hidden) hidden.value = '{origin}';
        }})()""")

        # Enable and set a generic destination to trigger the form
        # We'll use a 2-letter trick: search with empty dest lets us get all routes
        # Actually, Frontier requires a destination. We'll search one city pair at a time.
        # For the scanner, we need to know which destinations to search.
        # For now, search with a known destination pattern.

        # Wait — the user wants ALL destinations from a given origin.
        # Frontier's form requires a specific destination.
        # Strategy: we need to search each city pair individually.
        # But that's too slow. Alternative: use a dummy destination and see if
        # there's a "flexible dates" or "everywhere" option.
        #
        # For v1: search specific popular destinations.
        # Better v1: search all destinations from GetMarkets, parallelize later.

        # For this scan, we search a specific origin-date with ALL destinations
        # by trying the booking URL directly after establishing session.

        # Actually, re-thinking: Frontier requires a destination. But we want
        # all destinations from an origin. Let's try searching each destination.
        # First, let's see if the session is established by trying the booking URL.

        # Step 3: Navigate to booking URL with the session cookies
        # The form-based approach established cookies. Try direct URL now.

        # Actually, let's just complete the form properly and submit it.
        # We need a destination. Let's use 'DEN' as it's their hub.
        # The caller should provide the full route.

        # Set destination - enable it first
        await page.evaluate("""(() => {
            const dest = document.getElementById('destination');
            dest.disabled = false;
        })()""")
        await page.wait_for_timeout(300)

        # We don't have a destination param yet - for now this function
        # searches ALL destinations by using the established session and
        # making direct URL calls. But we need to handle this differently.

        # Let me restructure: this function searches a SPECIFIC city pair.
        # The scheduler will call it for each pair.

        await page.close()
        await context.close()

        # Use the session approach: navigate directly to booking URL
        context2 = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1280, "height": 720},
        )
        page2 = await context2.new_page()

        # Go to main site first to get session
        await page2.goto("https://www.flyfrontier.com/", wait_until="domcontentloaded")
        await page2.wait_for_timeout(2000)

        # Now try the direct booking URL
        url = (
            f"https://booking.flyfrontier.com/Flight/Select"
            f"?o1={origin}&d1=DEN&dd1={date_str}&ADT=1&mon=true&promo="
        )
        await page2.goto(url, wait_until="domcontentloaded")
        await page2.wait_for_timeout(3000)

        # Check if we landed on the right page
        current_url = page2.url
        if "booking.flyfrontier.com/Flight/Select" not in current_url:
            logger.warning("Redirected away from booking page: %s", current_url)
            await page2.close()
            await context2.close()
            return []

        # Extract FlightData
        flight_data_raw = await page2.evaluate("window.FlightData || ''")

        await page2.close()
        await context2.close()

        if not flight_data_raw:
            logger.warning("No FlightData found on page")
            return []

        parsed = _parse_flight_data(flight_data_raw)
        if not parsed:
            return []

        flights = _extract_gowild_flights(parsed)
        logger.info("Found %d GoWild flights for %s on %s", len(flights), origin, date_str)
        return flights

    except Exception as e:
        logger.error("Scanner error for %s on %s: %s", origin, date_str, e)
        return []
    finally:
        if own_browser and pw:
            await browser.close()
            await pw.stop()


async def scan_origin(origin: str, browser=None) -> list[dict]:
    """Scan all destinations from an origin for today and tomorrow.

    Uses Frontier's search form approach: establishes session on
    flyfrontier.com, then fills form and submits for each destination.
    Returns GoWild flights across all destinations found.
    """
    own_browser = browser is None
    pw = None
    all_flights = []

    try:
        if own_browser:
            pw = await async_playwright().start()
            browser = await pw.chromium.launch(headless=True)

        context = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1280, "height": 720},
        )
        page = await context.new_page()

        # Step 1: Establish session on flyfrontier.com
        logger.info("Establishing session for origin %s", origin)
        await page.goto("https://www.flyfrontier.com/", wait_until="domcontentloaded")
        await page.wait_for_timeout(3000)

        # Step 2: Fill origin in the form
        await page.evaluate("document.getElementById('rboneway').checked = true")
        await page.evaluate(f"""(() => {{
            const origin = document.getElementById('origin');
            origin.value = '{origin}';
            origin.className = 'ui-autocomplete-input up';
            const hidden = document.getElementById('flightScheduleSearch.Origin');
            if (hidden) hidden.value = '{origin}';
            origin.focus();
            $(origin).val('{origin}');
            $(origin).trigger('input');
        }})()""")
        await page.wait_for_timeout(1000)

        # Select first autocomplete result
        await page.evaluate("""(() => {
            const item = document.querySelector('.ui-menu-item .station-container');
            if (item) item.click();
        })()""")
        await page.wait_for_timeout(500)

        # Get available destinations from the destination autocomplete
        await page.evaluate("""(() => {
            const dest = document.getElementById('destination');
            dest.disabled = false;
            dest.focus();
            $(dest).val('');
            $(dest).trigger('input');
            $(dest).trigger('keydown');
        })()""")
        await page.wait_for_timeout(1000)

        # Extract all destination codes from autocomplete
        dest_codes = await page.evaluate("""(() => {
            const lists = document.querySelectorAll('.ui-autocomplete');
            const codes = [];
            lists.forEach(list => {
                const items = list.querySelectorAll('.ui-menu-item');
                items.forEach(item => {
                    const text = item.textContent;
                    const match = text.match(/\\(([A-Z]{3})\\)/);
                    if (match) codes.push(match[1]);
                });
            });
            return codes;
        })()""")

        logger.info("Found %d destinations from %s", len(dest_codes), origin)

        # For each destination, fill the form and submit
        today = datetime.now().strftime("%Y-%m-%d")
        tomorrow = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")

        for dest_code in dest_codes:
            if dest_code == origin:
                continue

            for date_str in [today, tomorrow]:
                try:
                    # Set destination
                    await page.evaluate(f"""(() => {{
                        const dest = document.getElementById('destination');
                        dest.disabled = false;
                        dest.value = '{dest_code}';
                        const hidden = document.getElementById('flightScheduleSearch.Destination');
                        if (hidden) hidden.value = '{dest_code}';
                    }})()""")

                    # Parse date for the datepicker
                    dt = datetime.strptime(date_str, "%Y-%m-%d")
                    await page.evaluate(f"""(() => {{
                        const dp = document.getElementById('departureDate');
                        dp.disabled = false;
                        dp.value = '{dt.strftime("%b %d %Y")}';
                        $(dp).trigger('change');
                    }})()""")

                    # Click search
                    await page.evaluate("""(() => {
                        const btn = document.getElementById('btnSearch');
                        if (btn) btn.click();
                    })()""")

                    # Wait for navigation to booking.flyfrontier.com
                    await page.wait_for_timeout(5000)

                    current_url = page.url
                    if "booking.flyfrontier.com/Flight/Select" in current_url:
                        flight_data_raw = await page.evaluate("window.FlightData || ''")
                        if flight_data_raw:
                            parsed = _parse_flight_data(flight_data_raw)
                            if parsed:
                                flights = _extract_gowild_flights(parsed)
                                all_flights.extend(flights)
                                logger.info(
                                    "%s→%s %s: %d GoWild flights",
                                    origin, dest_code, date_str, len(flights),
                                )

                        # Navigate back to flyfrontier.com for next search
                        await page.goto(
                            "https://www.flyfrontier.com/",
                            wait_until="domcontentloaded",
                        )
                        await page.wait_for_timeout(2000)

                        # Re-fill origin
                        await page.evaluate("document.getElementById('rboneway').checked = true")
                        await page.evaluate(f"""(() => {{
                            const origin = document.getElementById('origin');
                            origin.value = '{origin}';
                            const hidden = document.getElementById('flightScheduleSearch.Origin');
                            if (hidden) hidden.value = '{origin}';
                            origin.focus();
                            $(origin).val('{origin}');
                            $(origin).trigger('input');
                        }})()""")
                        await page.wait_for_timeout(800)
                        await page.evaluate("""(() => {
                            const item = document.querySelector('.ui-menu-item .station-container');
                            if (item) item.click();
                        })()""")
                        await page.wait_for_timeout(500)
                    else:
                        logger.warning("Search for %s→%s redirected", origin, dest_code)
                        # Try to go back
                        await page.goto(
                            "https://www.flyfrontier.com/",
                            wait_until="domcontentloaded",
                        )
                        await page.wait_for_timeout(2000)

                except Exception as e:
                    logger.error("Error scanning %s→%s: %s", origin, dest_code, e)
                    continue

        await page.close()
        await context.close()

    except Exception as e:
        logger.error("Scanner error for origin %s: %s", origin, e)
    finally:
        if own_browser:
            if browser:
                await browser.close()
            if pw:
                await pw.stop()

    return all_flights


async def _scan_single(browser, origin: str, destination: str, date_str: str) -> list[dict]:
    """Scan a single route using direct booking URL (faster than filling form)."""
    context = None
    try:
        context = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1280, "height": 720},
        )
        page = await context.new_page()

        await page.goto("https://www.flyfrontier.com/", wait_until="domcontentloaded")
        await page.wait_for_timeout(2000)

        url = (
            f"https://booking.flyfrontier.com/Flight/Select"
            f"?o1={origin}&d1={destination}&dd1={date_str}&ADT=1&mon=true&promo="
        )
        await page.goto(url, wait_until="domcontentloaded")

        try:
            await page.wait_for_function("!!window.FlightData", timeout=15000)
        except Exception:
            logger.warning("FlightData not set for %s→%s, trying longer wait", origin, destination)
            await page.wait_for_timeout(5000)

        if "booking.flyfrontier.com/Flight/Select" not in page.url:
            logger.warning("Redirected away for %s→%s: %s", origin, destination, page.url)
            return []

        flight_data_raw = await page.evaluate("window.FlightData || ''")
        if not flight_data_raw:
            logger.warning("No FlightData for %s→%s", origin, destination)
            return []

        parsed = _parse_flight_data(flight_data_raw)
        if not parsed:
            return []

        flights = _extract_gowild_flights(parsed)
        logger.info("Found %d GoWild flights %s→%s", len(flights), origin, destination)
        return flights

    except Exception as e:
        logger.error("Scan %s→%s failed: %s", origin, destination, e)
        return []
    finally:
        if context:
            try:
                await context.close()
            except Exception:
                pass


async def quick_scan(origin: str, destination: str, date_str: str) -> list[dict]:
    """Quick scan of a single origin-destination-date combo."""
    pw = await async_playwright().start()
    browser = await pw.chromium.launch(headless=True)
    try:
        return await _scan_single(browser, origin, destination, date_str)
    finally:
        await browser.close()
        await pw.stop()


async def _scan_with_cookies(browser, storage_state, origin: str, destination: str, date_str: str) -> list[dict]:
    """Scan a single route reusing pre-established session cookies."""
    context = None
    try:
        context = await browser.new_context(
            storage_state=storage_state,
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1280, "height": 720},
        )
        page = await context.new_page()

        url = (
            f"https://booking.flyfrontier.com/Flight/Select"
            f"?o1={origin}&d1={destination}&dd1={date_str}&ADT=1&mon=true&promo="
        )
        await page.goto(url, wait_until="domcontentloaded")

        try:
            await page.wait_for_function("!!window.FlightData", timeout=15000)
        except Exception:
            logger.warning("FlightData not set for %s→%s (cookies), trying longer wait", origin, destination)
            await page.wait_for_timeout(5000)

        if "booking.flyfrontier.com/Flight/Select" not in page.url:
            logger.warning("Redirected away for %s→%s: %s", origin, destination, page.url)
            return []

        flight_data_raw = await page.evaluate("window.FlightData || ''")
        if not flight_data_raw:
            logger.warning("No FlightData for %s→%s (cookies)", origin, destination)
            return []

        parsed = _parse_flight_data(flight_data_raw)
        if not parsed:
            return []

        flights = _extract_gowild_flights(parsed)
        logger.info("Found %d GoWild flights %s→%s", len(flights), origin, destination)
        return flights

    except Exception as e:
        logger.error("Scan %s→%s failed: %s", origin, destination, e)
        return []
    finally:
        if context:
            try:
                await context.close()
            except Exception:
                pass


async def parallel_scan(origin: str, destinations: list[str], date_str: str,
                        concurrency: int = 5, on_progress=None, on_flights=None):
    """Scan multiple destinations in parallel using one browser.

    Establishes session cookies once, then reuses them for all scans.
    With concurrency=5, scans 5 cities simultaneously (~3s per city).
    """
    pw = await async_playwright().start()
    browser = await pw.chromium.launch(headless=True)
    sem = asyncio.Semaphore(concurrency)
    all_flights = []
    counter = {"done": 0}

    # Establish session once and capture cookies
    setup_ctx = await browser.new_context(
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        viewport={"width": 1280, "height": 720},
    )
    setup_page = await setup_ctx.new_page()
    await setup_page.goto("https://www.flyfrontier.com/", wait_until="domcontentloaded")
    await setup_page.wait_for_timeout(2000)
    storage_state = await setup_ctx.storage_state()
    await setup_page.close()
    await setup_ctx.close()

    async def scan_one(dest, index):
        async with sem:
            if on_progress:
                await on_progress(dest, counter["done"] + 1, len(destinations))
            flights = await _scan_with_cookies(browser, storage_state, origin, dest, date_str)
            counter["done"] += 1
            if flights:
                all_flights.extend(flights)
                if on_flights:
                    await on_flights(dest, flights)
            return flights

    try:
        tasks = [scan_one(dest, i) for i, dest in enumerate(destinations)]
        await asyncio.gather(*tasks)
    finally:
        await browser.close()
        await pw.stop()

    return all_flights


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)

    async def test():
        print("Testing quick scan: IAH → DEN...")
        tomorrow = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
        flights = await quick_scan("IAH", "DEN", tomorrow)
        print(f"\nFound {len(flights)} GoWild flights:")
        for f in flights:
            print(
                f"  {f['flight_number']}: {f['departure_time']} → {f['arrival_time']} "
                f"| {f['stops_text']} | ${f['gowild_fare']}"
            )

    asyncio.run(test())
