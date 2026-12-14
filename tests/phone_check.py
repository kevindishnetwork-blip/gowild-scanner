"""
Uses the app the way phones do, and tries to break it: weak signal, midnight, fast taps, the
Back button, small screens, odd links. It runs on this PC against the demo (demo_server.py),
with made-up flights. Nothing here touches the real site or Frontier.

    .venv\\Scripts\\python tests\\phone_check.py              every check
    .venv\\Scripts\\python tests\\phone_check.py signal       only those with "signal" in the name

It uses the browser the scanner uses, at phone sizes. An iPhone's own browser can still differ,
so look at a real one now and then.
"""
import asyncio
import json
import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if (ROOT / ".browsers").exists():
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(ROOT / ".browsers"))
from playwright.async_api import async_playwright  # noqa: E402

SITE = "http://127.0.0.1:8010"
LOADED = "!document.querySelector('.spinner') && document.querySelector('.flight-count')"
CITY, TODAY, TOMORROW = ".city-selector-value", ".date-tab >> nth=0", ".date-tab >> nth=1"
CHECKS = []


def check(title):
    def add(fn):
        CHECKS.append((title, fn))
        return fn
    return add


def expect(ok, detail=""):
    if not ok:
        raise AssertionError(detail or "not as expected")


class Phone:
    """Opens the app on a fresh phone: nothing remembered, and every request for flights noted."""

    def __init__(self, browser, device):
        self.browser, self.device, self.open_ones = browser, device, []

    async def open(self, path="/", size=None, clock=None, before=None, ready=True, worker=False, **more):
        looks = {**self.device, **({"viewport": size, "screen": size} if size else {}), **more}
        ctx = await self.browser.new_context(**looks, service_workers="allow" if worker else "block")
        self.open_ones.append(ctx)
        page = await ctx.new_page()
        page.asked, page.errors = [], []
        page.on("request", lambda r: page.asked.append(r.url.split("scan-all?")[1]) if "scan-all?" in r.url else None)
        page.on("pageerror", lambda e: page.errors.append(str(e)))
        if clock:
            await page.clock.install(time=clock)
        if before:
            await before(page)
        await page.goto(SITE + path, wait_until="domcontentloaded")
        if ready:
            await page.wait_for_function(LOADED, timeout=20000)
        return page

    async def pass_time(self, page, seconds):
        """Let the phone's clock run on, slowly enough for answers to arrive in between."""
        for _ in range(0, seconds, 10):
            await page.clock.run_for(10000)
            await page.wait_for_timeout(120)

    async def pick(self, page, text):
        await page.tap(".city-selector")
        await page.wait_for_timeout(420)
        await page.fill("#city-search", text)
        await page.tap(".city-item >> nth=0")
        await page.wait_for_timeout(450)
        await page.wait_for_function(LOADED)

    async def close(self):
        for ctx in self.open_ones:
            await ctx.close()
        self.open_ones = []


async def codes(page):
    return await page.eval_on_selector_all(".city-item-code", "all => all.map(x => x.textContent)")


# ── opening it ───────────────────────────────────────────────────────────────

@check("First visit: opens once, and a quick tap sticks")
async def _(phone):
    page = await phone.open(worker=True)
    await page.tap(TOMORROW)
    await page.wait_for_timeout(2500)
    expect("Tomorrow" in await page.inner_text(".date-tab.active"), "thrown back to Today")
    expect(len(page.asked) == 2, f"asked for flights {len(page.asked)} times instead of 2")


@check("Remembers the city, and a link's city comes first")
async def _(phone):
    page = await phone.open()
    await phone.pick(page, "atl")
    for path, city in (("/", "Atlanta"), ("/?from=LAS", "Las Vegas"), ("/?from=nope", "Atlanta")):
        await page.goto(SITE + path)
        await page.wait_for_function(LOADED)
        expect(city in await page.inner_text(CITY), f"{path} opened at {await page.inner_text(CITY)}")


@check("Odd links do no harm")
async def _(phone):
    for query in ("?ref=%3Cimg%20src%3Dx%20onerror%3Dalert(1)%3E", "?from=%3Cscript%3E", "?ref=" + "A" * 400, "?popup=1"):
        ran = []

        async def watch(page):
            page.on("dialog", lambda d: (ran.append(d.message), asyncio.ensure_future(d.dismiss())))
        page = await phone.open("/" + query, before=watch)
        await page.wait_for_timeout(400)
        expect(not ran and not page.errors, f"{query[:20]}: {ran or page.errors}")


@check("Works with storage blocked, as in private browsing")
async def _(phone):
    page = await phone.open(before=lambda p: p.add_init_script(
        "Object.defineProperty(window, 'localStorage', {get() { throw new Error('blocked'); }})"))
    expect(not page.errors, str(page.errors))


# ── time passing ─────────────────────────────────────────────────────────────

@check("Left open past midnight, the days move along")
async def _(phone):
    # Tonight's midnight: the server turns away days that are not around the real today.
    tonight = datetime.now().replace(hour=23, minute=58, second=0, microsecond=0)
    first, second = tonight + timedelta(days=1), tonight + timedelta(days=2)
    for tab, day in ((TODAY, first), (TOMORROW, second)):
        page = await phone.open(clock=tonight)
        await page.tap(tab)
        await page.wait_for_timeout(400)
        await phone.pass_time(page, 250)
        tabs = " ".join(" ".join([await t.inner_text() for t in await page.query_selector_all(".date-tab")]).split())
        expect(all(f"{d:%b} {d.day}" in tabs for d in (first, second)), tabs)
        expect(f"{day:%Y-%m-%d}" in page.asked[-1], f"asked for {page.asked[-1]}")


@check("Back after an hour away, it brings itself up to date")
async def _(phone):
    page = await phone.open()
    page.asked.clear()
    await page.evaluate("""() => { const later = Date.now() + 3600000; Date.now = () => later;
                                   document.dispatchEvent(new Event('visibilitychange')); }""")
    await page.wait_for_timeout(500)
    expect(page.asked, "did not ask for newer flights")


@check("A flight that lands after midnight says so")
async def _(phone):
    page = await phone.open()
    await page.evaluate("""() => { state.flights = [1, 0].map(next => ({origin: 'DEN', destination: 'ATL', is_next_day: next,
        departure_time: '8:16 PM', arrival_time: '1:11 AM', duration: '2 hrs', flight_number: 'F9 1450', stops: 0,
        gowild_fare: 15.41, scanned_at: new Date().toISOString()})); render(); }""")
    said = ["next day" in (await card.inner_text()).lower() for card in await page.query_selector_all(".flight-card")]
    expect(said == [True, False], str(said))


# ── weak signal ──────────────────────────────────────────────────────────────

@check("No signal: says so, and recovers when the signal is back")
async def _(phone):
    page = await phone.open()
    await page.context.set_offline(True)
    await page.tap(TOMORROW)
    await page.wait_for_timeout(500)
    expect("Check your signal" in await page.inner_text("#app"), "no message")
    await page.context.set_offline(False)
    await page.evaluate("window.dispatchEvent(new Event('online'))")
    await page.wait_for_timeout(700)
    expect("Check your signal" not in await page.inner_text("#app"), "still shows the error")


@check("Weak signal: no endless spinner, and it tries again by itself")
async def _(phone):
    stuck = []

    async def before(page):
        async def answer(route):
            if not stuck:
                await route.continue_()
        await page.route("**/api/scan-all*", answer)
    page = await phone.open(clock=datetime.now(), before=before)
    stuck.append(True)
    await page.tap(TOMORROW)
    await phone.pass_time(page, 30)
    expect("Check your signal" in await page.inner_text("#app"), "still spinning after 30 seconds")
    stuck.clear()
    await phone.pass_time(page, 70)
    expect("Check your signal" not in await page.inner_text("#app"), "did not try again")


@check("Opened with no signal: a plain page, then the app by itself")
async def _(phone):
    page = await phone.open(worker=True)
    await page.evaluate("navigator.serviceWorker.ready")
    await page.wait_for_timeout(600)
    await page.context.set_offline(True)
    await page.goto(SITE + "/", wait_until="commit")
    await page.wait_for_timeout(400)
    expect("No signal" in await page.inner_text("body"), "the browser's own error page")
    await page.context.set_offline(False)
    await page.wait_for_selector(".flight-count", timeout=8000)


@check("Server trouble: a plain message")
async def _(phone):
    page = await phone.open(before=lambda p: p.route("**/api/scan-all*", lambda r: r.fulfill(status=502, body="<html>")))
    expect("Could not reach the server" in await page.inner_text("#app") and not page.errors, str(page.errors))


# ── tapping around ───────────────────────────────────────────────────────────

@check("Fast taps: the last one wins")
async def _(phone):
    slow = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")

    async def before(page):
        async def answer(route):
            if slow in route.request.url:
                await asyncio.sleep(1)
            await route.continue_()
        await page.route("**/api/scan-all*", answer)
    page = await phone.open(before=before)
    await page.tap(TOMORROW)
    await page.wait_for_timeout(80)
    await page.tap(TODAY)
    await page.wait_for_timeout(1600)
    url = f"{SITE}/api/scan-all?origin=DEN&date={datetime.now():%Y-%m-%d}&auto=1"
    real = len(json.loads(urllib.request.urlopen(url, timeout=10).read())["flights"])
    shown = len(await page.query_selector_all(".flight-card"))
    expect(shown == real and "Today" in await page.inner_text(".date-tab.active"), f"{shown} shown, {real} real")


@check("The Back button closes the city list, then leaves the app")
async def _(phone):
    page = await phone.open()
    for _ in range(2):
        await page.tap(".city-selector")
        await page.wait_for_timeout(420)
        await page.go_back()
        await page.wait_for_timeout(420)
        expect(page.url.startswith(SITE) and not await page.query_selector("#city-search"), "left the app")
    await phone.pick(page, "tampa")
    expect("Tampa" in await page.inner_text(CITY), await page.inner_text(CITY))
    await page.go_back()
    await page.wait_for_timeout(400)
    expect(not page.url.startswith(SITE), "needs more than one Back to leave")


@check("The city list survives being closed and opened in a hurry")
async def _(phone):
    page = await phone.open()
    await page.evaluate("openModal(); setTimeout(closeModal, 60); setTimeout(openModal, 180)")
    await page.wait_for_timeout(900)
    expect(await page.query_selector("#modal.open #city-search") and not page.errors, str(page.errors or "it vanished"))


@check("City search understands what people type")
async def _(phone):
    page = await phone.open()
    await page.tap(".city-selector")
    missed = []
    for typed, want in (("new york", "EWR"), ("nyc", "EWR"), ("florida", "MCO"), ("texas", "IAH"), ("washington", "DCA"),
                        ("ohare", "ORD"), ("O'Hare", "ORD"), ("st louis", "STL"), ("St. Louis", "STL"), ("la", "LAX"),
                        ("las", "LAS"), ("den", "DEN"), ("  denver ", "DEN"), ("fort worth", "DFW"), ("raleigh", "RDU")):
        await page.fill("#city-search", typed)
        if want not in await codes(page):
            missed.append(typed)
    expect(not missed, f"nothing useful for: {missed}")
    await page.fill("#city-search", "zzz")
    expect(await codes(page) == [] and "No matching cities" in await page.inner_text("#city-list"), "nonsense finds cities")


@check("The Install bar stays once flights load")
async def _(phone):
    async def before(page):
        await page.add_init_script("""addEventListener('DOMContentLoaded', () => setTimeout(() => {
            const offer = new Event('beforeinstallprompt'); offer.prompt = () => {}; offer.userChoice = Promise.resolve({});
            dispatchEvent(offer); }, 5))""")

        async def answer(route):
            await asyncio.sleep(0.3)
            await route.continue_()
        await page.route("**/api/scan-all*", answer)
    page = await phone.open(before=before)
    expect(await page.query_selector(".install-banner"), "it disappeared")


def made_up(cities, flights):
    """Answers for the app, with these counts by city and these flights for (city, day)."""
    days = [(datetime.now() + timedelta(days=n)).strftime("%Y-%m-%d") for n in (0, 1)]
    counts = {code: {day: n for day, n in zip(days, pair) if n} for code, pair in cities.items()}

    async def answer(route):
        query = dict(part.split("=") for part in route.request.url.split("?")[1].split("&"))
        n = counts.get(query["origin"], {}).get(query["date"], 0) if flights else 0
        await route.fulfill(json={"cities": counts, "checked": {"routes": 0}, "rechecking": True, "flights": [
            {"origin": query["origin"], "destination": "LAS", "departure_time": "9:00 AM", "arrival_time": "10:00 AM",
             "duration": "2 hrs", "flight_number": f"F9 {i}", "stops": 0, "gowild_fare": 15.41,
             "scanned_at": datetime.now().astimezone().isoformat()} for i in range(n)]})
    return lambda page: page.route("**/api/scan-all*", answer)


@check("A city with no flights points to the ones that have some")
async def _(phone):
    page = await phone.open("/?from=MIA", before=made_up({"DEN": (1, 10), "ATL": (0, 5), "LAS": (3, 0)}, True))
    chips = [" ".join((await c.inner_text()).split()) for c in await page.query_selector_all(".chip")]
    expect(chips == ["Denver 10 tomorrow", "Atlanta 5 tomorrow", "Las Vegas 3 today"], str(chips))
    expect("few minutes" not in await page.inner_text("#app"), "promises results in a few minutes")
    await page.tap(".chip >> nth=0")
    await page.wait_for_timeout(400)
    expect("Denver" in await page.inner_text(CITY) and len(await page.query_selector_all(".flight-card")) == 10, "did not go there")
    await page.goto(SITE + "/")
    await page.wait_for_function(LOADED)
    await page.tap(".city-selector")
    expect((await codes(page))[:3] == ["DEN", "ATL", "LAS"], f"the city list starts with {(await codes(page))[:3]}")


@check("It opens on the day that has flights, and says where more are")
async def _(phone):
    page = await phone.open("/?from=ATL", before=made_up({"DEN": (1, 10), "ATL": (0, 5)}, True))
    expect("Tomorrow" in await page.inner_text(".date-tab.active"), "opened on an empty Today")
    expect(len(await page.query_selector_all(".flight-card")) == 5, "tomorrow's flights are missing")
    await phone.pick(page, "denver")
    await page.tap(TODAY)
    await page.wait_for_timeout(400)
    expect("See 10 flights from Denver tomorrow" in await page.inner_text("#app"), "does not mention tomorrow's 10")
    page = await phone.open("/?from=MIA", before=made_up({}, False))
    expect(not await page.query_selector(".elsewhere") and not page.errors, "points somewhere when nobody has flights")


# ── screens ──────────────────────────────────────────────────────────────────

@check("Smallest phones: nothing cut off, whatever the city")
async def _(phone):
    page = await phone.open(size={"width": 320, "height": 568})
    cut = await page.evaluate("""() => { const bad = []; for (const from of CITIES) { state.origin = from;
        state.flights = CITIES.map(to => ({origin: from.code, destination: to.code, departure_time: '10:55 PM', is_next_day: 1,
            arrival_time: '12:20 AM', duration: '4 hrs 48 min', flight_number: 'F9 4967', stops: 0, gowild_fare: 15.41,
            scanned_at: new Date().toISOString()})); render();
        if (document.body.scrollWidth > innerWidth) bad.push(from.code + ' too wide');
        for (const e of document.querySelectorAll('.city-selector-value, .flight-destination, .flight-time, .book-btn'))
            if (e.scrollWidth > e.clientWidth + 1 || e.getBoundingClientRect().right > innerWidth) { bad.push(from.code + ': ' + e.innerText); break; }
        } return bad; }""")
    expect(not cut, "; ".join(cut[:3]))


@check("A phone on its side leaves room for the flights")
async def _(phone):
    page = await phone.open(size={"width": 844, "height": 390})
    await page.evaluate("[document.scrollingElement, document.body].forEach(e => e.scrollTo(0, 300))")
    below = await page.evaluate("document.querySelector('.header').getBoundingClientRect().bottom")
    expect(below <= 0, f"the header still covers {below / 390:.0%} of the screen")


@check("iPhones do not zoom into the search box")
async def _(phone):
    page = await phone.open()
    await page.tap(".city-selector")
    size = await page.evaluate("parseFloat(getComputedStyle(document.getElementById('city-search')).fontSize)")
    expect(size >= 16, f"its text is {size:g}px; iPhones zoom in below 16")


# ── the landing page ─────────────────────────────────────────────────────────

@check("Landing page fits, opens its questions and has no dead links")
async def _(phone):
    for width in (320, 412):
        page = await phone.open("/landing", size={"width": width, "height": 800}, ready=False)
        await page.wait_for_timeout(900)
        await page.tap(".faq-q >> nth=0")
        await page.wait_for_timeout(400)
        expect(not await page.evaluate("document.documentElement.scrollWidth > innerWidth"), f"too wide at {width}")
        expect(await page.evaluate("document.querySelector('.faq-a').getBoundingClientRect().height > 10"), "question stays shut")
        dead = await page.eval_on_selector_all("a", """all => all.filter(a => a.offsetParent && !a.closest('nav')
            && ['', '#'].includes(a.getAttribute('href') || '')).map(a => a.innerText)""")
        expect(not dead and not page.errors, str(dead or page.errors))


@check("Score card days are right around midnight in other time zones")
async def _(phone):
    card = {"fare": 16, "min_flights": 10, "examples": [], "checked_at": None, "last_check": None, "days": [
        {"date": f"2026-12-{day}", "flights": 60, "seats": 12, "routes": 9, "cities": []} for day in (13, 14)]}
    for zone, at, want in (("America/New_York", "2026-12-14T05:30:00+00:00", ["Sunday", "Today"]),
                           ("Pacific/Honolulu", "2026-12-14T07:00:00+00:00", ["Today", "Tomorrow"])):
        page = await phone.open("/landing", clock=datetime.fromisoformat(at), timezone_id=zone, ready=False,
                                before=lambda p: p.route("**/api/scorecard", lambda r: r.fulfill(json=card)))
        await page.wait_for_timeout(800)
        names = await page.eval_on_selector_all(".score-when", "all => all.map(x => x.textContent)")
        expect(names == want, f"{zone}: {names}")


# ── running them ─────────────────────────────────────────────────────────────

def demo_answers():
    try:
        return urllib.request.urlopen(SITE + "/health", timeout=2).status == 200
    except OSError:
        return False


async def run(wanted):
    failed = 0
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        for name in ("iPhone 13", "Pixel 7"):
            device = {k: v for k, v in pw.devices[name].items() if k != "default_browser_type"}
            print(f"\n{name}")
            for title, fn in CHECKS:
                if wanted not in title.lower():
                    continue
                phone = Phone(browser, device)
                try:
                    await fn(phone)
                    print(f"  ok    {title}", flush=True)
                except Exception as e:
                    failed += 1
                    print(f"  FAIL  {title}\n        {(str(e) or type(e).__name__).splitlines()[0][:200]}", flush=True)
                finally:
                    await phone.close()
        await browser.close()
    print(f"\n{'All fine' if not failed else f'{failed} failed'}: {len([1 for t, _ in CHECKS if wanted in t.lower()])} checks on 2 phones")
    return failed


def main():
    demo = None
    if not demo_answers():
        demo = subprocess.Popen([sys.executable, str(ROOT / "tests" / "demo_server.py")], cwd=ROOT,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(60):
            if demo_answers():
                break
            time.sleep(0.5)
    try:
        return 1 if asyncio.run(run(" ".join(sys.argv[1:]).lower())) else 0
    finally:
        if demo:
            demo.kill()


if __name__ == "__main__":
    sys.exit(main())
