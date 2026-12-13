"""
Runs GoWild Scanner on http://127.0.0.1:8010 with made-up data, so you can look at the
app and the back office without touching the real data and without contacting Frontier.

    .venv\\Scripts\\python tests\\demo_server.py [folder]

Everything it writes goes to a separate demo folder (default: gowild-demo in the temp
folder). The back office there starts with no password: the one-time setup code is in
setup-code.txt inside that folder. Delete the folder to start the demo over.

To see a public copy as well (the app only, fed from the demo above):

    .venv\\Scripts\\python tests\\demo_server.py --public     starts it on http://127.0.0.1:8011
    .venv\\Scripts\\python tests\\demo_server.py --carry      one trip of the carrier between the two
"""

import os
import random
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PUBLIC, CARRY = "--public" in sys.argv[1:], "--carry" in sys.argv[1:]
_folders = [a for a in sys.argv[1:] if not a.startswith("--")]
HOME_DIR = Path(tempfile.gettempdir()) / "gowild-demo"
DEMO_DIR = Path(_folders[0]) if _folders else (Path(str(HOME_DIR) + "-public") if PUBLIC else HOME_DIR)
DEMO_DIR.mkdir(parents=True, exist_ok=True)
os.environ["GOWILD_DATA_DIR"] = str(DEMO_DIR)
for name in ("GOWILD_DB_PATH", "GOWILD_ADMIN_PASSWORD", "GOWILD_CACHE_TTL", "GOWILD_MIRROR",
             "GOWILD_MIRROR_KEY_SHA256", "GOWILD_SERVER", "GOWILD_WORKER_KEY"):
    os.environ.pop(name, None)
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

# The demo carrier's key. It only ever opens the demo public copy on this machine.
DEMO_KEY = "demo-carrier-key-for-this-machine-only-000000"
PUBLIC_PORT = 8011
if PUBLIC:
    import hashlib
    os.environ["GOWILD_MIRROR"] = "1"
    os.environ["GOWILD_MIRROR_KEY_SHA256"] = hashlib.sha256(DEMO_KEY.encode()).hexdigest()

if CARRY:
    import config
    import mirror_relay
    carrier = mirror_relay.Carrier("http://127.0.0.1:8010", config.worker_key(),
                                   f"http://127.0.0.1:{PUBLIC_PORT}", DEMO_KEY)
    try:
        print(mirror_relay.describe(carrier.round_trip()) or "The public copy is already up to date.")
    except mirror_relay.CarrierError as e:
        sys.exit(str(e))
    sys.exit(0)

import server  # noqa: E402  (after the environment is set)
from backoffice import APP_CITIES, iso  # noqa: E402

PORT = 8010


def seed(office):
    conn = office._conn()
    if office._meta_get("demo_seeded"):
        return
    for table in ("markets", "usage_daily", "city_interest", "device_days", "events_daily", "donations", "scan_attempts",
                  "scan_batches", "flights", "scan_log", "direct_routes", "route_stats", "direct_flights"):
        conn.execute(f"DELETE FROM {table}")   # a half-finished earlier run
    conn.commit()
    rng = random.Random(7)

    # A made-up route list: big cities reach many places, small ones a few.
    markets = []
    for rank, origin in enumerate(APP_CITIES):
        others = [c for c in APP_CITIES if c != origin]
        count = rng.randint(28, 40) if rank < 16 else rng.randint(6, 18)
        markets.append({"fromStation": origin, "toStations": rng.sample(others, count)})
    office.set_markets(markets)
    office.update_settings({"donate_url": "https://example.com/donate"})

    # Two weeks of people using the app.
    devices = [office.device_key(f"demo-device-{i:03d}") for i in range(70)]
    for back in range(13, -1, -1):
        day = office.day(-back)
        people = rng.sample(devices, rng.randint(6, 12) + (13 - back))
        for device in people:
            lookups = rng.randint(1, 7)
            conn.execute("INSERT INTO device_days (day, device, lookups) VALUES (?, ?, ?)", (day, device, lookups))
            for _ in range(lookups):
                origin = APP_CITIES[min(int(rng.expovariate(0.22)), len(APP_CITIES) - 1)]
                conn.execute(
                    "INSERT INTO usage_daily (day, origin, lookups) VALUES (?, ?, 1) "
                    "ON CONFLICT(day, origin) DO UPDATE SET lookups = lookups + 1", (day, origin))
    for kind, count in (("prompt_shown", 41), ("donate_click", 6), ("prompt_later", 29), ("already_donated", 3)):
        conn.execute("INSERT INTO events_daily (day, kind, n) VALUES (?, ?, ?)", (office.day(-1), kind, count))
    conn.commit()
    for back, amount, name, method in ((9, 16, "Sam R.", "Venmo"), (6, 16, "", "PayPal"), (5, 25, "Dana", "PayPal"),
                                       (2, 16, "J. Ortiz", "Cash App"), (0, 10, "", "Venmo")):
        office.add_donation(amount, name, method, "", office.day(-back))

    # Which routes fly nonstop, as far as a scanner would know by now: about one in five does,
    # a third of the others have had a look that found none, and the rest are still unknown.
    now = office.now()
    for route in office.routes("app")[0]:
        roll = rng.random()
        if roll < 0.2:
            conn.execute("INSERT INTO direct_routes (origin, destination, seen_at, looked_at) VALUES (?, ?, ?, ?)",
                         (*route, iso(now - timedelta(minutes=rng.uniform(1, 2000))), iso(now)))
        elif roll < 0.45:
            conn.execute("INSERT INTO direct_routes (origin, destination, looked_at, misses) VALUES (?, ?, ?, 1)",
                         (*route, iso(now - timedelta(minutes=rng.uniform(1, 4000)))))
    conn.commit()

    # What a scanner would have found so far today, on the routes it keeps checking.
    days = [office.day(0), office.day(1)]
    popular = set(office.popular())
    fares = [15.41, 15.41, 15.41, 13.91, 30.81]      # the last one is a trip with a layover
    all_flights, checked, listed = [], [], []
    for origin, dest in office.covered(office.settings()):
        for date in days:
            roll = rng.random()
            if (origin, dest) in popular:
                age = rng.uniform(0, 6)
            elif roll < 0.12:
                continue                      # not reached yet
            else:
                age = rng.uniform(0, 28) if roll < 0.4 else rng.uniform(30, 330)
            at = now - timedelta(minutes=age)
            flights = []
            if rng.random() < 0.2:
                for _ in range(rng.randint(1, 3)):
                    hour, minute, length = rng.randint(5, 21), rng.choice((0, 15, 30, 45)), rng.randint(70, 290)
                    land = hour * 60 + minute + length
                    clock = lambda m: f"{(m // 60 - 1) % 12 + 1}:{m % 60:02d} {'AM' if (m // 60) % 24 < 12 else 'PM'}"
                    fare = rng.choice(fares)
                    flights.append({
                        "origin": origin, "destination": dest, "date": date,
                        "flight_number": f"F9 {rng.randint(100, 4999)}",
                        "departure_time": clock(hour * 60 + minute), "arrival_time": clock(land),
                        "duration": f"{length // 60} hr {length % 60} min",
                        "stops": int(fare > 16), "stops_text": "1 Stop DEN" if fare > 16 else "Nonstop",
                        "gowild_fare": fare, "standard_fare": float(rng.randint(79, 260)),
                        "departure_utc": (now + timedelta(hours=rng.uniform(1, 5) + 24 * days.index(date))).isoformat(),
                        "scanned_at": at.isoformat(),
                    })
            all_flights += flights
            checked.append((origin, dest, date, at, len(flights)))
            # The score card counts every nonstop flight listed: these, and the ones with no GoWild seat.
            leaves = (now + timedelta(hours=rng.uniform(1, 5) + 24 * days.index(date))).isoformat()
            nonstop = [(f["flight_number"], f["departure_utc"], f["gowild_fare"], f["standard_fare"])
                       for f in flights if not f["stops"]]
            nonstop += [(f"F9 {rng.randint(5000, 5999)}", leaves, None, float(rng.randint(79, 260)))
                        for _ in range(rng.randint(0, 3))]
            listed += [(origin, dest, date, *one, iso(at)) for one in nonstop]
    # The flights go in through the cache's own connection, so finish that before writing here.
    office.cache.store_flights(all_flights, scanned_routes=[
        {"origin": o, "destination": d, "date": date} for o, d, date, _, _ in checked])
    conn.executemany(
        "INSERT OR REPLACE INTO direct_flights (origin, destination, date, flight_number, departure_utc, "
        "gowild_fare, standard_fare, seen_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", listed)
    for origin, dest, date, at, count in checked:
        conn.execute("UPDATE scan_log SET scanned_at = ? WHERE origin = ? AND destination = ? AND date = ?",
                     (at.isoformat(), origin, dest, date))
        conn.execute(
            "INSERT OR REPLACE INTO scan_attempts (origin, destination, date, attempted_at, status, flights, leased_at) "
            "VALUES (?, ?, ?, ?, 'ok', ?, NULL)", (origin, dest, date, iso(at), count))
    # A backup that checked in a minute ago, and covered for three hours yesterday.
    office._meta_set("standbys", {"backup-1": {
        "label": "shed-pi", "place": 1, "at": iso(now - timedelta(seconds=90)), "feeding": False,
        "searching": False, "browser": True, "cover": {
            "from": iso(now - timedelta(hours=26)), "to": iso(now - timedelta(hours=23)), "searches": 22}}}, commit=False)
    for i in range(34):
        found = rng.choice((0, 0, 1, 2, 3))
        conn.execute(
            "INSERT INTO scan_batches (at, worker, searches, ok, blocked, errors, flights, seconds) "
            "VALUES (?, 'pc-demo', 12, ?, 0, ?, ?, ?)",
            (iso(now - timedelta(seconds=100 * (34 - i))), 12 if i % 9 else 11, 0 if i % 9 else 1, found,
             rng.uniform(27, 36)))
    conn.commit()
    for origin, minutes in ((APP_CITIES[1], 4), (APP_CITIES[20], 37)):     # two cities someone is looking at
        conn.execute("INSERT OR REPLACE INTO city_interest (origin, at) VALUES (?, ?)",
                     (origin, iso(now - timedelta(minutes=minutes))))
    conn.commit()
    office._meta_set("worker_seen", {"id": "pc-demo", "at": iso(now)})
    office._meta_set("demo_seeded", True)


if __name__ == "__main__":
    import uvicorn

    if PUBLIC:
        print(f"GoWild Scanner public copy demo: http://127.0.0.1:{PUBLIC_PORT}/  (no back office)")
        print("Fill it from the demo server with:  python tests/demo_server.py --carry")
        uvicorn.run(server.app, host="127.0.0.1", port=PUBLIC_PORT, log_level="warning")
    else:
        seed(server.office)
        print(f"GoWild Scanner demo: http://127.0.0.1:{PORT}/  (back office: /admin)")
        print(f"Demo data folder: {DEMO_DIR}")
        uvicorn.run(server.app, host="127.0.0.1", port=PORT, log_level="warning")
