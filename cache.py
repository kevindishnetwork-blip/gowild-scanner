"""
SQLite-backed cache for GoWild flight scan results.
Stores flights with a timestamp so old results can be hidden or cleaned up.
"""

import sqlite3
import threading
from datetime import datetime, timedelta, timezone

import config

DB_PATH = config.DB_PATH
CACHE_TTL_MINUTES = 10

FLIGHT_FIELDS = (
    "origin", "destination", "date", "flight_number", "departure_time", "arrival_time",
    "departure_utc", "arrival_utc", "duration", "stops", "stops_text", "gowild_fare",
    "standard_fare", "economy_fare", "seats_remaining", "is_next_day", "scanned_at",
)


def connect(db_path: str) -> sqlite3.Connection:
    """Open the shared database the way every part of the app should."""
    conn = sqlite3.connect(db_path, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def _now() -> str:
    return datetime.now(tz=timezone.utc).isoformat()


def _has_left(departure_utc: str | None) -> bool:
    """Has this flight gone? One without a usable departure time counts as still to come."""
    try:
        leaves = datetime.fromisoformat(str(departure_utc or "").strip().replace("Z", "+00:00"))
    except ValueError:
        return False
    if leaves.tzinfo is None:
        leaves = leaves.replace(tzinfo=timezone.utc)
    return leaves <= datetime.now(tz=timezone.utc)


class FlightCache:
    def __init__(self, db_path: str | None = None):
        self._db_path = str(db_path or DB_PATH)
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._init_db()

    def _get_conn(self) -> sqlite3.Connection:
        if not hasattr(self._local, "conn") or self._local.conn is None:
            self._local.conn = connect(self._db_path)
        return self._local.conn

    def _init_db(self):
        conn = self._get_conn()
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS flights (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                origin TEXT NOT NULL,
                destination TEXT NOT NULL,
                date TEXT NOT NULL,
                flight_number TEXT,
                departure_time TEXT,
                arrival_time TEXT,
                departure_utc TEXT,
                arrival_utc TEXT,
                duration TEXT,
                stops INTEGER DEFAULT 0,
                stops_text TEXT DEFAULT 'Nonstop',
                gowild_fare REAL,
                standard_fare REAL,
                economy_fare REAL,
                seats_remaining INTEGER,
                is_next_day INTEGER DEFAULT 0,
                scanned_at TEXT NOT NULL,
                UNIQUE(origin, destination, date, flight_number)
            );

            CREATE INDEX IF NOT EXISTS idx_origin_date
                ON flights(origin, date);

            CREATE TABLE IF NOT EXISTS scan_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                origin TEXT NOT NULL,
                destination TEXT,
                date TEXT NOT NULL,
                scanned_at TEXT NOT NULL,
                flight_count INTEGER DEFAULT 0,
                UNIQUE(origin, destination, date)
            );

            CREATE INDEX IF NOT EXISTS idx_scan_origin
                ON scan_log(origin, scanned_at);
        """)
        conn.commit()

    def store_flights(self, flights: list[dict], scanned_routes: list[dict] | None = None):
        """Store a batch of scanned flights.

        scanned_routes lists every origin/destination/date the scanner just looked at.
        Those routes are replaced outright, so a flight that has sold out since the
        last scan disappears, and a route with no results still counts as checked.
        """
        conn = self._get_conn()
        now = _now()

        for sr in (scanned_routes or []):
            conn.execute(
                "DELETE FROM flights WHERE origin = ? AND destination = ? AND date = ?",
                (sr.get("origin", ""), sr.get("destination", ""), sr.get("date", "")),
            )

        for f in flights:
            conn.execute("""
                INSERT INTO flights
                    (origin, destination, date, flight_number, departure_time,
                     arrival_time, departure_utc, arrival_utc, duration, stops,
                     stops_text, gowild_fare, standard_fare, economy_fare,
                     seats_remaining, is_next_day, scanned_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(origin, destination, date, flight_number)
                DO UPDATE SET
                    departure_time=excluded.departure_time,
                    arrival_time=excluded.arrival_time,
                    departure_utc=excluded.departure_utc,
                    arrival_utc=excluded.arrival_utc,
                    duration=excluded.duration,
                    stops=excluded.stops,
                    stops_text=excluded.stops_text,
                    gowild_fare=excluded.gowild_fare,
                    standard_fare=excluded.standard_fare,
                    economy_fare=excluded.economy_fare,
                    seats_remaining=excluded.seats_remaining,
                    is_next_day=excluded.is_next_day,
                    scanned_at=excluded.scanned_at
            """, (
                f.get("origin", ""), f.get("destination", ""), f.get("date", ""),
                f.get("flight_number", ""), f.get("departure_time", ""),
                f.get("arrival_time", ""), f.get("departure_utc", ""),
                f.get("arrival_utc", ""), f.get("duration", ""),
                f.get("stops", 0), f.get("stops_text", "Nonstop"), f.get("gowild_fare", 0),
                f.get("standard_fare", 0), f.get("economy_fare", 0),
                f.get("seats_remaining"), int(f.get("is_next_day", False)),
                f.get("scanned_at") or now,
            ))

        # Update scan log from flights
        origins_dates = set()
        for f in flights:
            key = (f.get("origin", ""), f.get("destination", ""), f.get("date", ""))
            origins_dates.add(key)

        for origin, dest, date in origins_dates:
            count = sum(
                1 for f in flights
                if f.get("origin") == origin and f.get("destination") == dest and f.get("date") == date
            )
            self._log_scan(conn, origin, dest, date, now, count)

        # Also log scanned routes with 0 results so they count as checked
        for sr in (scanned_routes or []):
            key = (sr.get("origin", ""), sr.get("destination", ""), sr.get("date", ""))
            if key in origins_dates:
                continue
            self._log_scan(conn, *key, now, 0)

        conn.commit()

    @staticmethod
    def _log_scan(conn, origin: str, dest: str, date: str, at: str, count: int):
        """Note that a route was checked. There is one row per route and day, and it is written
        afresh each time rather than updated, so its id only ever grows. That id is the change
        number the public copy uses to ask for "everything checked since"."""
        conn.execute("DELETE FROM scan_log WHERE origin = ? AND destination = ? AND date = ?",
                     (origin, dest, date))
        conn.execute(
            "INSERT INTO scan_log (origin, destination, date, scanned_at, flight_count) "
            "VALUES (?, ?, ?, ?, ?)", (origin, dest, date, at, count))

    # ── carrying the list to a public copy ───────────────────────────────────

    def changes_since(self, after: int = 0, limit: int = 400, max_fare: float | None = None) -> dict:
        """Routes checked since change number `after`, oldest first, each with the flights it
        has now (only those at or under `max_fare`, when one is given). `more` says there is
        another piece to fetch from `cursor`."""
        conn = self._get_conn()
        after, limit = max(0, int(after)), max(1, min(int(limit), 2000))
        columns = ", ".join(FLIGHT_FIELDS)
        fare, fare_args = ("", ()) if max_fare is None else (" AND gowild_fare <= ?", (float(max_fare),))
        conn.execute("BEGIN")   # one consistent look at both tables
        try:
            rows = conn.execute(
                "SELECT id, origin, destination, date, scanned_at FROM scan_log "
                "WHERE id > ? ORDER BY id LIMIT ?", (after, limit + 1)).fetchall()
            more, rows = len(rows) > limit, rows[:limit]
            routes = []
            for r in rows:
                flights = conn.execute(
                    f"SELECT {columns} FROM flights WHERE origin = ? AND destination = ? AND date = ?{fare}",
                    (r["origin"], r["destination"], r["date"], *fare_args)).fetchall()
                routes.append({
                    "origin": r["origin"], "destination": r["destination"], "date": r["date"],
                    "scanned_at": r["scanned_at"], "flights": [dict(f) for f in flights],
                })
        finally:
            conn.rollback()
        return {"routes": routes, "cursor": rows[-1]["id"] if rows else after, "more": more}

    def apply_changes(self, routes: list[dict], reset: bool = False) -> int:
        """Public copy: take routes exactly as the private server has them, with the same
        flights and the same "checked at" times. With reset, empty the list first."""
        conn = self._get_conn()
        marks = ", ".join("?" for _ in FLIGHT_FIELDS)
        if reset:
            conn.execute("DELETE FROM flights")
            conn.execute("DELETE FROM scan_log")
        for route in routes:
            key = (route["origin"], route["destination"], route["date"])
            conn.execute("DELETE FROM flights WHERE origin = ? AND destination = ? AND date = ?", key)
            for f in route["flights"]:
                row = dict(f, origin=key[0], destination=key[1], date=key[2])
                row["scanned_at"] = row.get("scanned_at") or route["scanned_at"]
                conn.execute(
                    f"INSERT OR REPLACE INTO flights ({', '.join(FLIGHT_FIELDS)}) VALUES ({marks})",
                    [row.get(name) for name in FLIGHT_FIELDS])
            self._log_scan(conn, *key, route["scanned_at"], len(route["flights"]))
        conn.commit()
        return len(routes)

    def route_count(self) -> int:
        return self._get_conn().execute("SELECT COUNT(*) FROM scan_log").fetchone()[0]

    def get_flights(
        self, origin: str, date: str | None = None, max_age_minutes: int = CACHE_TTL_MINUTES,
        max_fare: float | None = None,
    ) -> list[dict]:
        """Get cached GoWild flights from an origin, optionally filtered by date and by the
        highest fare to show. Flights that have already left are not among them."""
        conn = self._get_conn()
        cutoff = (datetime.now(tz=timezone.utc) - timedelta(minutes=max_age_minutes)).isoformat()
        fare, fare_args = ("", ()) if max_fare is None else (" AND gowild_fare <= ?", (float(max_fare),))

        if date:
            rows = conn.execute(f"""
                SELECT * FROM flights
                WHERE origin = ? AND date = ? AND scanned_at > ?{fare}
                ORDER BY departure_time
            """, (origin, date, cutoff, *fare_args)).fetchall()
        else:
            rows = conn.execute(f"""
                SELECT * FROM flights
                WHERE origin = ? AND scanned_at > ?{fare}
                ORDER BY date, departure_time
            """, (origin, cutoff, *fare_args)).fetchall()

        return [dict(r) for r in rows if not _has_left(r["departure_utc"])]

    def cities_with_flights(self, dates: list[str], max_age_minutes: int = CACHE_TTL_MINUTES,
                            max_fare: float | None = None) -> dict[str, dict[str, int]]:
        """How many flights there are to show from each city on each of these days. Cities with
        none are left out."""
        conn = self._get_conn()
        cutoff = (datetime.now(tz=timezone.utc) - timedelta(minutes=max_age_minutes)).isoformat()
        fare, fare_args = ("", ()) if max_fare is None else (" AND gowild_fare <= ?", (float(max_fare),))
        found: dict[str, dict[str, int]] = {}
        for r in conn.execute(
                f"SELECT origin, date, departure_utc FROM flights WHERE date IN ({', '.join('?' for _ in dates)}) "
                f"AND scanned_at > ?{fare}", (*dates, cutoff, *fare_args)):
            if not _has_left(r["departure_utc"]):
                days = found.setdefault(r["origin"], {})
                days[r["date"]] = days.get(r["date"], 0) + 1
        return found

    def get_all_origins(self) -> list[dict]:
        """Get list of all origins with their latest scan info."""
        conn = self._get_conn()
        rows = conn.execute("""
            SELECT origin, MAX(scanned_at) as last_scan, SUM(flight_count) as total_flights
            FROM scan_log
            GROUP BY origin
            ORDER BY last_scan DESC
        """).fetchall()
        return [dict(r) for r in rows]

    def scan_summary(self, origin: str, date: str) -> dict:
        """How much of an origin's day has been checked, and how recently."""
        conn = self._get_conn()
        row = conn.execute("""
            SELECT COUNT(*) AS routes, MAX(scanned_at) AS newest, MIN(scanned_at) AS oldest
            FROM scan_log WHERE origin = ? AND date = ?
        """, (origin, date)).fetchone()
        return {"routes": row["routes"], "newest": row["newest"], "oldest": row["oldest"]}

    def is_stale(self, origin: str, date: str, max_age_minutes: int = CACHE_TTL_MINUTES) -> bool:
        """Check if cached data for an origin+date is stale or missing."""
        conn = self._get_conn()
        cutoff = (datetime.now(tz=timezone.utc) - timedelta(minutes=max_age_minutes)).isoformat()
        row = conn.execute("""
            SELECT COUNT(*) as cnt FROM scan_log
            WHERE origin = ? AND date = ? AND scanned_at > ?
        """, (origin, date, cutoff)).fetchone()
        return row["cnt"] == 0

    def cleanup(self, max_age_hours: int = 24, past: str | None = None):
        """Remove old cached data, and anything for days before `past` (yesterday on this
        machine's clock unless told otherwise)."""
        conn = self._get_conn()
        cutoff = (datetime.now(tz=timezone.utc) - timedelta(hours=max_age_hours)).isoformat()
        past = past or (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        conn.execute("DELETE FROM flights WHERE scanned_at < ? OR date < ?", (cutoff, past))
        conn.execute("DELETE FROM scan_log WHERE scanned_at < ? OR date < ?", (cutoff, past))
        conn.commit()
