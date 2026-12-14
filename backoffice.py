"""
Back office for GoWild Scanner.

Holds what the owner looks at and changes: who is using the app, donations, settings,
and how the scanner is doing. It also decides what the scanner should search next.
There is no web framework in here; server.py puts it on HTTP.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone

import config
from cache import FlightCache, connect

# The cities the app lets people pick, in the app's own order (its "popular" ones first).
APP_CITIES = [
    "DEN", "LAX", "LAS", "MCO", "ATL", "PHX", "MIA", "DFW", "ORD", "IAH", "SFO", "SEA",
    "EWR", "BOS", "DCA", "TPA",
    "ABQ", "ALB", "ANC", "AUA", "AUS", "BDL", "BNA", "BOI", "BUF", "BWI", "CHS", "CLE",
    "CLT", "CMH", "CUN", "CVG", "DTW", "FLL", "IND", "JAX", "MCI", "MKE", "MSP", "MSY",
    "OAK", "ONT", "PBI", "PDX", "PHL", "PIT", "RDU", "RSW", "SAN", "SAV", "SJU", "SLC",
    "SMF", "SNA", "STL",
]
_APP_RANK = {code: i for i, code in enumerate(APP_CITIES)}
# The same cities by name, as the app lists them.
CITY_NAMES = {
    "DEN": "Denver", "LAX": "Los Angeles", "LAS": "Las Vegas", "MCO": "Orlando", "ATL": "Atlanta",
    "PHX": "Phoenix", "MIA": "Miami", "DFW": "Dallas/Fort Worth", "ORD": "Chicago O'Hare",
    "IAH": "Houston", "SFO": "San Francisco", "SEA": "Seattle", "EWR": "Newark", "BOS": "Boston",
    "DCA": "Washington Reagan", "TPA": "Tampa", "ABQ": "Albuquerque", "ALB": "Albany",
    "ANC": "Anchorage", "AUA": "Aruba", "AUS": "Austin", "BDL": "Hartford", "BNA": "Nashville",
    "BOI": "Boise", "BUF": "Buffalo", "BWI": "Baltimore", "CHS": "Charleston", "CLE": "Cleveland",
    "CLT": "Charlotte", "CMH": "Columbus", "CUN": "Cancun", "CVG": "Cincinnati", "DTW": "Detroit",
    "FLL": "Fort Lauderdale", "IND": "Indianapolis", "JAX": "Jacksonville", "MCI": "Kansas City",
    "MKE": "Milwaukee", "MSP": "Minneapolis", "MSY": "New Orleans", "OAK": "Oakland",
    "ONT": "Ontario", "PBI": "West Palm Beach", "PDX": "Portland", "PHL": "Philadelphia",
    "PIT": "Pittsburgh", "RDU": "Raleigh", "RSW": "Fort Myers", "SAN": "San Diego",
    "SAV": "Savannah", "SJU": "San Juan", "SLC": "Salt Lake City", "SMF": "Sacramento",
    "SNA": "Orange County", "STL": "St. Louis",
}

EVENT_KINDS = ("prompt_shown", "donate_click", "prompt_later", "already_donated")

# name: (kind, default, *limits)
SETTING_SPECS = {
    "scanner_enabled": ("bool", False),
    "popular_minutes": ("int", 5, 1, 120),
    "all_minutes": ("int", 30, 5, 1440),
    "popular_routes": ("int", 25, 0, 200),
    "tabs": ("int", 4, 1, 8),
    "searches_per_hour": ("int", 8, 0, 3600),   # the speed limit; 0 = none
    "scope": ("choice", "app", ("top", "app", "network")),
    "direct_only": ("bool", True),              # search only the routes seen flying nonstop
    "max_age_minutes": ("int", 600, 5, 1440),
    "max_fare": ("int", 16, 0, 2000),           # dollars; flights that cost more are not shown; 0 = show all
    "donate_url": ("url", ""),
    "donate_amount": ("int", 16, 1, 500),
    "donate_prompt": ("bool", True),
}

SETTING_LABELS = {
    "scanner_enabled": "Scanner",
    "popular_minutes": "Popular routes, minutes between checks",
    "all_minutes": "Other routes, minutes between checks",
    "popular_routes": "Routes treated as popular",
    "tabs": "Searches running at once",
    "searches_per_hour": "Most searches an hour",
    "scope": "Routes covered",
    "direct_only": "Nonstop routes only",
    "max_age_minutes": "Minutes a flight stays in the app",
    "max_fare": "Highest fare shown",
    "donate_url": "Donation link",
    "donate_amount": "Suggested donation",
    "donate_prompt": "Support pop-up",
}

TOP_CITIES = 16            # the ones the app lists as popular
LEASE_MINUTES = 4          # how long a handed-out search is held for the scanner that took it
INTEREST_MINUTES = 60      # a city counts as "being looked at" this long after someone's last lookup

# The public copy (see config.mirror_mode): what travels to it, and what comes back.
MIRROR_SETTINGS = ("max_age_minutes", "max_fare", "donate_url", "donate_amount", "donate_prompt")
MIRROR_USAGE_DAYS = 2      # today's and yesterday's counts travel back to the private server
MIRROR_MAX_DEVICES = 20000  # devices a day it reports; past this somebody is playing games
MIRROR_MAX_ROWS = 60000    # counts the private server reads from one report
MIRROR_FRESH_MINUTES = 5   # how long the public copy trusts "a scanner is at work" unrefreshed
SLOW_WEIGHTS = {"popular": 3, "wanted": 4, "all": 1}   # with a limit: how much oftener each kind comes round
SLOW_FIRST_LOOK = 5          # a city with nothing fresh for a day goes ahead of more from a city that has some
SLOW_NEVER_HOURS = 24        # ...and a route never checked counts as waiting this long
EVENING_HOUR = 17            # from here on most of today's flights have left, so tomorrow goes first
EVENING_SHARE = 0.04         # ...and a search for today is worth this much of one for tomorrow
STANDBY_QUIET_MINUTES = 10   # a backup steps in once everyone ahead of it has been quiet this long
STANDBY_RESTART_MINUTES = 3  # ...or this long after the public copy started and nobody ahead was heard
MARKETS_MAX_AGE_HOURS = 24  # refresh Frontier's route list once a day
PAUSE_STEPS = (10, 20, 40, 80, 160, 240)  # minutes to wait after trouble, growing each time
DIRECT_DAYS = 21           # a route counts as flying nonstop this long after a nonstop was last seen on it
LEARN_EVERY = 4            # nonstop routes only: one search in this many goes to finding out about a route
LOOK_AGAIN_DAYS = (3, 6, 12, 24, 30)   # days until another look at a route where no nonstop was found

SCORE_MIN_FLIGHTS = 10     # the score card for a day is shown once this many nonstop flights are checked
SCORE_EXAMPLES = 5         # real fares it lists beside the score

_ONE_STOP = re.compile(r"^1\s+stop\s+([A-Za-z]{3})$", re.IGNORECASE)
_FLIGHT_NUMBER = re.compile(r"^[A-Za-z0-9]{2} ?\d{1,5}$")


def _number(value, low: float, high: float) -> float | None:
    """A plain number inside the range, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value) if low <= value <= high else None


def flight_legs(origin: str, dest: str, flight: dict) -> list[tuple[str, str]]:
    """The nonstop flights one trip is made of, as far as its record says: the trip itself
    when it has no stops, or both halves when it has one stop and names the city."""
    stops = flight.get("stops")
    text = str(flight.get("stops_text") or "").strip()
    if stops == 0 and text.lower() in ("", "nonstop"):
        return [(origin, dest)]
    via = _ONE_STOP.match(text)
    if via and stops != 0:
        return [(origin, via.group(1).upper()), (via.group(1).upper(), dest)]
    return []


def _fare(flight: dict) -> float:
    try:
        return float(flight.get("gowild_fare"))
    except (TypeError, ValueError):
        return float("inf")


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):  # older rows were written as "...+00:00Z"
        text = text[:-1]
        if "+" not in text[10:] and "-" not in text[10:]:
            text += "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def is_code(value) -> bool:
    return isinstance(value, str) and len(value) == 3 and value.isalpha() and value.isupper()


def is_day(value) -> bool:
    if not (isinstance(value, str) and len(value) == 10):
        return False
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return False
    return True


def is_device(value) -> bool:
    return isinstance(value, str) and len(value) == 16 and all(c in "0123456789abcdef" for c in value)


def is_count(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 < value <= 10_000_000


_FLIGHT_TEXT = ("flight_number", "departure_time", "arrival_time", "departure_utc", "arrival_utc",
                "duration", "stops_text")
_FLIGHT_NUMBERS = ("stops", "gowild_fare", "standard_fare", "economy_fare", "seats_remaining",
                   "is_next_day")


def clean_flight(f: dict) -> dict:
    """One flight as handed to the public copy, cut down to plain short text and numbers."""
    out = {name: None if f.get(name) is None else str(f[name])[:60] for name in _FLIGHT_TEXT}
    for name in _FLIGHT_NUMBERS:
        value = f.get(name)
        out[name] = value if isinstance(value, (int, float)) and not isinstance(value, bool) else None
    out["flight_number"] = out["flight_number"] or ""
    out["stops"] = int(out["stops"] or 0)
    out["is_next_day"] = 1 if out["is_next_day"] else 0
    at = f.get("scanned_at")
    out["scanned_at"] = at if isinstance(at, str) and len(at) <= 40 and parse_iso(at) else None
    return out


class BackOffice:
    def __init__(self, cache: FlightCache | None = None, db_path: str | None = None,
                 default_max_age: int | None = None, mirror: bool = False, standby: bool = False):
        self.mirror = bool(mirror)        # True on the public copy
        self._utc_offset = None           # public copy or backup: home's clock, in minutes
        self._first_asked = None          # public copy: when a backup first asked, since the start
        self.cache = cache or FlightCache(db_path)
        self._db_path = str(db_path or config.DB_PATH)
        self._local = threading.local()
        self._lock = threading.Lock()
        self._memo: dict = {}
        self._defaults = {name: spec[1] for name, spec in SETTING_SPECS.items()}
        if default_max_age:
            self._defaults["max_age_minutes"] = max(5, min(1440, int(default_max_age)))
        self._init_db()
        if self.mirror or standby:
            self._utc_offset = (self._meta_get("mirror_clock") or {}).get("utc_offset")

    # ── plumbing ────────────────────────────────────────────────────────────

    def now(self) -> datetime:
        return datetime.now(tz=timezone.utc)

    def day(self, offset: int = 0) -> str:
        """A calendar day on this machine's clock, as YYYY-MM-DD. A public copy goes by the
        private server's clock once it has heard from it, so "today" means the same on both."""
        if self._utc_offset is None:
            here = datetime.now()
        else:
            here = self.now() + timedelta(minutes=self._utc_offset)
        return (here + timedelta(days=offset)).strftime("%Y-%m-%d")

    def _conn(self):
        if getattr(self._local, "conn", None) is None:
            self._local.conn = connect(self._db_path)
        return self._local.conn

    def _init_db(self):
        conn = self._conn()
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

            CREATE TABLE IF NOT EXISTS usage_daily (
                day TEXT NOT NULL, origin TEXT NOT NULL, lookups INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (day, origin));
            CREATE TABLE IF NOT EXISTS city_interest (origin TEXT PRIMARY KEY, at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS device_days (
                day TEXT NOT NULL, device TEXT NOT NULL, lookups INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (day, device));
            CREATE TABLE IF NOT EXISTS events_daily (
                day TEXT NOT NULL, kind TEXT NOT NULL, n INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (day, kind));

            CREATE TABLE IF NOT EXISTS donations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                day TEXT NOT NULL, amount_cents INTEGER NOT NULL,
                name TEXT, method TEXT, note TEXT, created_at TEXT NOT NULL);

            CREATE TABLE IF NOT EXISTS markets (
                origin TEXT NOT NULL, destination TEXT NOT NULL,
                PRIMARY KEY (origin, destination));
            CREATE TABLE IF NOT EXISTS scan_attempts (
                origin TEXT NOT NULL, destination TEXT NOT NULL, date TEXT NOT NULL,
                attempted_at TEXT, status TEXT, flights INTEGER DEFAULT 0, leased_at TEXT,
                PRIMARY KEY (origin, destination, date));
            CREATE TABLE IF NOT EXISTS route_stats (
                origin TEXT NOT NULL, destination TEXT NOT NULL,
                scans INTEGER NOT NULL DEFAULT 0, hits INTEGER NOT NULL DEFAULT 0,
                last_hit_at TEXT, PRIMARY KEY (origin, destination));
            -- What the searches have shown about nonstop flying, one row for each city pair:
            -- when a nonstop was last seen on it, when the pair itself was last searched, and
            -- how many of those searches in a row listed no nonstop.
            CREATE TABLE IF NOT EXISTS direct_routes (
                origin TEXT NOT NULL, destination TEXT NOT NULL,
                seen_at TEXT, looked_at TEXT, misses INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (origin, destination));
            -- Every nonstop flight the last search of a route listed for a day, with or without
            -- a GoWild seat (gowild_fare is NULL without one). The score card counts these.
            CREATE TABLE IF NOT EXISTS direct_flights (
                origin TEXT NOT NULL, destination TEXT NOT NULL, date TEXT NOT NULL,
                flight_number TEXT NOT NULL, departure_time TEXT, arrival_time TEXT,
                departure_utc TEXT, duration TEXT, gowild_fare REAL, standard_fare REAL,
                seats INTEGER, seen_at TEXT NOT NULL,
                PRIMARY KEY (origin, destination, date, flight_number));
            CREATE TABLE IF NOT EXISTS scan_batches (
                id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, worker TEXT,
                searches INTEGER, ok INTEGER, blocked INTEGER, errors INTEGER,
                flights INTEGER, seconds REAL);

            CREATE TABLE IF NOT EXISTS activity (
                id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL,
                kind TEXT NOT NULL, detail TEXT);

            CREATE TABLE IF NOT EXISTS mirror_seen (
                source TEXT NOT NULL, kind TEXT NOT NULL, day TEXT NOT NULL, key TEXT NOT NULL,
                n INTEGER NOT NULL, PRIMARY KEY (source, kind, day, key));
        """)
        conn.commit()
        if not self.mirror and conn.execute("SELECT 1 FROM direct_routes LIMIT 1").fetchone() is None:
            self._seed_direct()

    def _seed_direct(self):
        """The first time: learn the nonstop routes that the flights already on file show."""
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT origin, destination, stops, stops_text, scanned_at FROM flights").fetchall()
        except sqlite3.OperationalError:    # the flight list is kept somewhere else
            return
        for row in rows:
            when = parse_iso(row["scanned_at"])
            for a, b in flight_legs(row["origin"], row["destination"], dict(row)):
                if when and is_code(a) and is_code(b) and a != b:
                    conn.execute(
                        "INSERT INTO direct_routes (origin, destination, seen_at) VALUES (?, ?, ?) "
                        "ON CONFLICT(origin, destination) DO UPDATE SET "
                        "seen_at = MAX(COALESCE(seen_at, ''), excluded.seen_at)", (a, b, iso(when)))
        conn.commit()

    def _meta_get(self, key: str, default=None):
        row = self._conn().execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def _meta_set(self, key: str, value, commit: bool = True):
        conn = self._conn()
        conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value)),
        )
        if commit:
            conn.commit()

    def log(self, kind: str, detail: str = ""):
        conn = self._conn()
        conn.execute("INSERT INTO activity (at, kind, detail) VALUES (?, ?, ?)",
                     (iso(self.now()), kind, detail[:300]))
        conn.execute("DELETE FROM activity WHERE id <= (SELECT MAX(id) FROM activity) - 500")
        conn.commit()

    def activity(self, limit: int = 30) -> list[dict]:
        rows = self._conn().execute(
            "SELECT at, kind, detail FROM activity ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    # ── settings ────────────────────────────────────────────────────────────

    def settings(self) -> dict:
        out = dict(self._defaults)
        for row in self._conn().execute("SELECT key, value FROM settings"):
            if row["key"] in SETTING_SPECS:
                out[row["key"]] = json.loads(row["value"])
        return out

    def fare_cap(self, settings: dict | None = None) -> float | None:
        """The highest fare the app shows, or None for no cap. A GoWild seat on a nonstop
        costs about $15; one with a layover costs more, because each leg adds its taxes."""
        cap = (settings or self.settings())["max_fare"]
        return float(cap) if cap else None

    def update_settings(self, changes: dict) -> dict:
        """Validate and save settings. Raises ValueError with a message fit to show."""
        clean = {}
        for key, value in (changes or {}).items():
            spec = SETTING_SPECS.get(key)
            if not spec:
                raise ValueError(f"Unknown setting: {key}")
            kind = spec[0]
            if kind == "bool":
                if not isinstance(value, bool):
                    raise ValueError(f"{key} must be on or off")
            elif kind == "int":
                if isinstance(value, bool) or not isinstance(value, (int, float)) or value != int(value):
                    raise ValueError(f"{key} must be a whole number")
                value = int(value)
                if not spec[2] <= value <= spec[3]:
                    raise ValueError(f"{key} must be between {spec[2]} and {spec[3]}")
            elif kind == "choice":
                if value not in spec[2]:
                    raise ValueError(f"{key} must be one of: {', '.join(spec[2])}")
            elif kind == "url":
                value = str(value or "").strip()
                if value and not (value.startswith("https://") and len(value) <= 300
                                  and " " not in value and '"' not in value and "<" not in value):
                    raise ValueError("The donation link must start with https://")
            clean[key] = value
        conn = self._conn()
        before = self.settings()
        for key, value in clean.items():
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, json.dumps(value)),
            )
        conn.commit()
        self._memo.clear()
        def show(value):
            return "on" if value is True else "off" if value is False else (str(value) or "none")

        changed = [f"{SETTING_LABELS[k]}: {show(before[k])} to {show(v)}"
                   for k, v in clean.items() if before[k] != v]
        if changed:
            self.log("settings", "; ".join(changed))
        return self.settings()

    # ── usage ───────────────────────────────────────────────────────────────

    @staticmethod
    def device_key(raw: str | None) -> str | None:
        """Turn the app's random device id into a short one-way key."""
        raw = (raw or "").strip()
        if not 8 <= len(raw) <= 64:
            return None
        return hashlib.sha256(("gw-device:" + raw).encode()).hexdigest()[:16]

    def record_lookup(self, origin: str, device: str | None = None):
        conn = self._conn()
        day = self.day()
        conn.execute(
            "INSERT INTO usage_daily (day, origin, lookups) VALUES (?, ?, 1) "
            "ON CONFLICT(day, origin) DO UPDATE SET lookups = lookups + 1", (day, origin))
        conn.execute(   # the scanner moves this city's routes to the front of the line
            "INSERT INTO city_interest (origin, at) VALUES (?, ?) "
            "ON CONFLICT(origin) DO UPDATE SET at = excluded.at", (origin, iso(self.now())))
        key = self.device_key(device)
        if key:
            conn.execute(
                "INSERT INTO device_days (day, device, lookups) VALUES (?, ?, 1) "
                "ON CONFLICT(day, device) DO UPDATE SET lookups = lookups + 1", (day, key))
        conn.commit()

    def record_event(self, kind: str) -> bool:
        if kind not in EVENT_KINDS:
            return False
        conn = self._conn()
        conn.execute(
            "INSERT INTO events_daily (day, kind, n) VALUES (?, ?, 1) "
            "ON CONFLICT(day, kind) DO UPDATE SET n = n + 1", (self.day(), kind))
        conn.commit()
        return True

    def usage(self) -> dict:
        conn = self._conn()
        today, d7, d14, d30 = self.day(), self.day(-6), self.day(-13), self.day(-29)

        def one(sql, *args):
            return conn.execute(sql, args).fetchone()[0] or 0

        lookups = {r["day"]: r["n"] for r in conn.execute(
            "SELECT day, SUM(lookups) AS n FROM usage_daily WHERE day >= ? GROUP BY day", (d14,))}
        people = {r["day"]: r["n"] for r in conn.execute(
            "SELECT day, COUNT(*) AS n FROM device_days WHERE day >= ? GROUP BY day", (d14,))}
        days = [self.day(-i) for i in range(13, -1, -1)]
        events = {kind: 0 for kind in EVENT_KINDS}
        for r in conn.execute(
                "SELECT kind, SUM(n) AS n FROM events_daily WHERE day >= ? GROUP BY kind", (d30,)):
            if r["kind"] in events:
                events[r["kind"]] = r["n"]
        return {
            "today": {"lookups": lookups.get(today, 0), "people": people.get(today, 0)},
            "week": {
                "lookups": sum(lookups.get(d, 0) for d in days[7:]),
                "lookups_before": sum(lookups.get(d, 0) for d in days[:7]),
                "people": one("SELECT COUNT(DISTINCT device) FROM device_days WHERE day >= ?", d7),
                "people_before": one(
                    "SELECT COUNT(DISTINCT device) FROM device_days WHERE day >= ? AND day < ?",
                    d14, d7),
            },
            "month": {
                "lookups": one("SELECT SUM(lookups) FROM usage_daily WHERE day >= ?", d30),
                "people": one("SELECT COUNT(DISTINCT device) FROM device_days WHERE day >= ?", d30),
            },
            "days": [{"day": d, "lookups": lookups.get(d, 0), "people": people.get(d, 0)}
                     for d in days],
            "top_origins": [dict(r) for r in conn.execute(
                "SELECT origin, SUM(lookups) AS lookups FROM usage_daily WHERE day >= ? "
                "GROUP BY origin ORDER BY lookups DESC, origin LIMIT 10", (d7,))],
            "prompt_30d": events,
        }

    # ── donations ───────────────────────────────────────────────────────────

    def add_donation(self, amount, name: str = "", method: str = "", note: str = "",
                     day: str | None = None) -> dict:
        try:
            cents = round(float(amount) * 100)
        except (TypeError, ValueError):
            raise ValueError("Enter the amount as a number, like 16")
        if not 1 <= cents <= 10_000_00:
            raise ValueError("The amount must be between $0.01 and $10,000")
        day = (day or self.day()).strip()
        try:
            datetime.strptime(day, "%Y-%m-%d")
        except ValueError:
            raise ValueError("The date must look like 2026-12-13")
        conn = self._conn()
        cur = conn.execute(
            "INSERT INTO donations (day, amount_cents, name, method, note, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (day, cents, name.strip()[:80], method.strip()[:40], note.strip()[:200],
             iso(self.now())))
        conn.commit()
        self.log("donation", f"Recorded ${cents / 100:.2f}" + (f" from {name.strip()[:80]}" if name.strip() else ""))
        return {"id": cur.lastrowid}

    def delete_donation(self, donation_id: int) -> bool:
        conn = self._conn()
        row = conn.execute("SELECT amount_cents FROM donations WHERE id = ?", (donation_id,)).fetchone()
        if not row:
            return False
        conn.execute("DELETE FROM donations WHERE id = ?", (donation_id,))
        conn.commit()
        self.log("donation", f"Removed a ${row['amount_cents'] / 100:.2f} entry")
        return True

    def donations(self) -> dict:
        conn = self._conn()
        rows = [dict(r) for r in conn.execute(
            "SELECT id, day, amount_cents, name, method, note FROM donations "
            "ORDER BY day DESC, id DESC LIMIT 500")]
        d30 = self.day(-29)
        total = conn.execute("SELECT COUNT(*) AS n, COALESCE(SUM(amount_cents), 0) AS cents FROM donations").fetchone()
        recent = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(amount_cents), 0) AS cents FROM donations WHERE day >= ?",
            (d30,)).fetchone()
        return {
            "rows": rows,
            "total_cents": total["cents"], "count": total["n"],
            "month_cents": recent["cents"], "month_count": recent["n"],
        }

    # ── the scanner's route list ────────────────────────────────────────────

    def set_markets(self, markets: list[dict]) -> int:
        """Replace Frontier's route list (as its public GetMarkets feed gives it)."""
        pairs = set()
        for market in markets or []:
            if not isinstance(market, dict):
                continue
            origin = str(market.get("fromStation", "")).strip().upper()
            if not is_code(origin):
                continue
            for dest in market.get("toStations") or []:
                dest = str(dest).strip().upper()
                if is_code(dest) and dest != origin:
                    pairs.add((origin, dest))
        if len(pairs) < 50:
            raise ValueError("That does not look like Frontier's route list")
        conn = self._conn()
        conn.execute("DELETE FROM markets")
        conn.executemany("INSERT INTO markets (origin, destination) VALUES (?, ?)", sorted(pairs))
        self._meta_set("markets_at", iso(self.now()), commit=False)
        conn.commit()
        self._memo.clear()
        return len(pairs)

    def markets_info(self) -> dict:
        at = self._meta_get("markets_at")
        count = self._conn().execute("SELECT COUNT(*) FROM markets").fetchone()[0]
        when = parse_iso(at)
        stale = when is None or self.now() - when > timedelta(hours=MARKETS_MAX_AGE_HOURS)
        return {"count": count, "updated_at": at, "stale": stale}

    @staticmethod
    def _route_order(route):
        origin, dest = route
        return (_APP_RANK.get(origin, 999), origin, _APP_RANK.get(dest, 999), dest)

    def routes(self, scope: str) -> tuple[list[tuple[str, str]], bool]:
        """Every route the scanner should cover. The flag says the list is a guess
        (Frontier's own route list hasn't been fetched yet)."""
        memo = self._memo.get(("routes", scope))
        if memo:
            return memo
        pairs = [(r["origin"], r["destination"])
                 for r in self._conn().execute("SELECT origin, destination FROM markets")]
        guessed = not pairs
        if guessed:
            pairs = [(o, d) for o in APP_CITIES for d in APP_CITIES if o != d]
        if scope == "top":
            pairs = [p for p in pairs if _APP_RANK.get(p[0], 999) < TOP_CITIES]
        elif scope != "network":
            pairs = [p for p in pairs if p[0] in _APP_RANK]
        pairs.sort(key=self._route_order)
        if not guessed:
            self._memo[("routes", scope)] = (pairs, False)
        return pairs, guessed

    # ── which routes fly nonstop ────────────────────────────────────────────
    #
    # Frontier's route list names every city pair it sells, most of them only with a change
    # of planes, and nothing in it says which pairs fly nonstop. That is learned from what
    # the searches show: a nonstop flight listed for the route, or a one-stop trip, which is
    # two nonstop flights. A GoWild seat on anything but a nonstop costs well over $16, so
    # with "nonstop routes only" the scanner spends its searches on the pairs it has seen
    # flying nonstop, and one search in LEARN_EVERY on finding out about another pair.

    def direct_pairs(self, now: datetime | None = None) -> set[tuple[str, str]]:
        """City pairs seen flying nonstop in the last DIRECT_DAYS days."""
        cutoff = iso((now or self.now()) - timedelta(days=DIRECT_DAYS))
        return {(r["origin"], r["destination"]) for r in self._conn().execute(
            "SELECT origin, destination FROM direct_routes WHERE seen_at >= ?", (cutoff,))}

    def covered(self, s: dict, now: datetime | None = None) -> list[tuple[str, str]]:
        """The routes the scanner keeps fresh: every route of the chosen cities, or with
        "nonstop routes only" just the ones seen flying nonstop lately."""
        routes, _ = self.routes(s["scope"])
        if not s["direct_only"]:
            return routes
        direct = self.direct_pairs(now)
        return [route for route in routes if route in direct]

    def _learn_direct(self, conn, now: str, origin: str, dest: str, result: dict, flights: list[dict]):
        """Note what one answered search showed about nonstop flying.

        The scanner says how many nonstop flights the page listed for the route ("nonstop")
        and which city pairs it showed flown nonstop ("legs"), on any fare. An older scanner
        says neither; then only the GoWild flights it found are gone by."""
        seen = set()
        legs = result.get("legs")
        for pair in (legs if isinstance(legs, list) else [])[:200]:
            if isinstance(pair, (list, tuple)) and len(pair) == 2:
                seen.add((str(pair[0]).upper(), str(pair[1]).upper()))
        for flight in flights:
            seen.update(flight_legs(origin, dest, flight))
        counted = result.get("nonstop")
        if isinstance(counted, int) and not isinstance(counted, bool) and counted > 0:
            seen.add((origin, dest))
        seen = {(a, b) for a, b in seen if is_code(a) and is_code(b) and a != b}
        conn.executemany(
            "INSERT INTO direct_routes (origin, destination, seen_at, misses) VALUES (?, ?, ?, 0) "
            "ON CONFLICT(origin, destination) DO UPDATE SET seen_at = excluded.seen_at, misses = 0",
            [(a, b, now) for a, b in sorted(seen)])
        if (origin, dest) in seen:
            conn.execute("UPDATE direct_routes SET looked_at = ? WHERE origin = ? AND destination = ?",
                         (now, origin, dest))
        else:
            conn.execute(
                "INSERT INTO direct_routes (origin, destination, looked_at, misses) VALUES (?, ?, ?, 1) "
                "ON CONFLICT(origin, destination) DO UPDATE SET "
                "looked_at = excluded.looked_at, misses = misses + 1", (origin, dest, now))

    def _keep_direct(self, conn, now: str, origin: str, dest: str, date: str, result: dict):
        """Keep every nonstop flight the page listed for the route that day, with or without
        a GoWild seat: the score card sets the seats against all of them. An older scanner
        does not list them, and then what is on file stays as it is."""
        listed = result.get("direct")
        if not isinstance(listed, list):
            return
        conn.execute("DELETE FROM direct_flights WHERE origin = ? AND destination = ? AND date = ?",
                     (origin, dest, date))
        text = lambda value: None if value is None else str(value)[:40]
        for place, item in enumerate(listed[:60]):
            if not isinstance(item, dict) or item.get("date") not in (None, "", date):
                continue    # not a flight, or one for another day
            number = str(item.get("flight_number") or "").strip()[:12]
            if not _FLIGHT_NUMBER.match(number):         # "F9 2341"
                if not item.get("departure_utc"):
                    continue
                number = f"? {place + 1}"    # a flight with no number still counts as one flight
            seats = _number(item.get("seats"), 0, 999)
            conn.execute(
                "INSERT OR REPLACE INTO direct_flights (origin, destination, date, flight_number, "
                "departure_time, arrival_time, departure_utc, duration, gowild_fare, standard_fare, "
                "seats, seen_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (origin, dest, date, number, text(item.get("departure_time")), text(item.get("arrival_time")),
                 text(item.get("departure_utc")), text(item.get("duration")),
                 _number(item.get("gowild_fare"), 0.01, 99999), _number(item.get("standard_fare"), 0, 99999),
                 None if seats is None else int(seats), now))

    def scorecard(self) -> dict:
        """The score card: for today and tomorrow, how many of the nonstop flights checked
        lately and still to leave have a GoWild seat the app shows, in all and for each
        departure city. `examples` are real fares on file to show beside it, and `last_check`
        is when a search last worked. A public copy has no list of every nonstop flight, so
        its counts are the ones the private server last sent."""
        s, now, conn = self.settings(), self.now(), self._conn()
        stamp = int(now.timestamp() // 20)      # worked out at most every 20 seconds
        memo = self._memo.get("scorecard")
        if memo and memo[0] == stamp:
            return memo[1]
        cap = self.fare_cap(s)
        fresh = iso(now - timedelta(minutes=s["max_age_minutes"]))
        dates = (self.day(0), self.day(1))
        if self.mirror:
            # The counts as last sent, matched to today and tomorrow by date; none once the
            # carrier has been away too long to trust them.
            sent = self._meta_get("mirror_score") or {}
            at = parse_iso(sent.get("at"))
            ok = at is not None and now - at <= timedelta(minutes=s["max_age_minutes"])
            by_date = {d["date"]: d for d in sent.get("days") or []} if ok else {}
            days = [dict(by_date.get(date) or {"date": date, "flights": 0, "seats": 0, "routes": 0})
                    for date in dates]
            checked = sent.get("checked_at") if any(d["flights"] for d in days) else None
        else:
            days, checked = [], None
            for date in dates:
                flights = seats = 0
                routes, cities = set(), {}
                for r in conn.execute(
                        "SELECT origin, destination, departure_utc, gowild_fare, seen_at FROM direct_flights "
                        "WHERE date = ? AND seen_at >= ?", (date, fresh)):
                    leaves = parse_iso(r["departure_utc"])
                    if leaves is not None and leaves <= now:
                        continue    # already gone
                    seat = int(r["gowild_fare"] is not None and (cap is None or r["gowild_fare"] <= cap))
                    flights += 1
                    seats += seat
                    routes.add((r["origin"], r["destination"]))
                    city = cities.setdefault(r["origin"], [0, 0])
                    city[0] += 1
                    city[1] += seat
                    checked = max(checked or "", r["seen_at"])
                days.append({"date": date, "flights": flights, "seats": seats, "routes": len(routes),
                             "cities": [{"origin": o, "flights": f, "seats": n} for o, (f, n) in cities.items()]})
        for day in days:    # each departure city by name, the ones with the most seats first
            day["cities"] = sorted(
                ({"origin": c["origin"], "name": CITY_NAMES.get(c["origin"], c["origin"]),
                  "flights": c["flights"], "seats": c["seats"]} for c in day.get("cities") or []),
                key=lambda c: (-c["seats"], -c["flights"], _APP_RANK.get(c["origin"], 999), c["origin"]))
        # Real fares to show: the nonstop flights in the app now that save the most, one a route.
        examples, seen = [], set()
        for r in conn.execute(
                "SELECT origin, destination, date, departure_utc, gowild_fare, standard_fare FROM flights "
                "WHERE stops = 0 AND scanned_at > ? AND gowild_fare > 0 AND (? IS NULL OR gowild_fare <= ?) "
                "AND standard_fare > gowild_fare ORDER BY standard_fare - gowild_fare DESC, origin, destination",
                (fresh, cap, cap)):
            leaves = parse_iso(r["departure_utc"])
            if (r["origin"], r["destination"]) in seen or (leaves is not None and leaves <= now):
                continue
            seen.add((r["origin"], r["destination"]))
            examples.append({"origin": r["origin"], "destination": r["destination"], "date": r["date"],
                             "gowild_fare": r["gowild_fare"], "standard_fare": r["standard_fare"]})
            if len(examples) >= SCORE_EXAMPLES:
                break
        last = conn.execute("SELECT MAX(scanned_at) FROM scan_log").fetchone()[0]
        out = {"days": days, "fare": None if cap is None else int(cap), "checked_at": checked,
               "min_flights": SCORE_MIN_FLIGHTS, "examples": examples, "last_check": last, "at": iso(now)}
        self._memo["scorecard"] = (stamp, out)
        return out

    @staticmethod
    def _clean_score(score) -> dict | None:
        """Public copy: keep only a well-formed score card from what was handed over."""
        if not isinstance(score, dict) or not isinstance(score.get("days"), list):
            return None
        days = []
        for day in score["days"][:2]:
            if not (isinstance(day, dict) and is_day(day.get("date"))):
                return None
            counts = [_number(day.get(name), 0, 1_000_000) for name in ("flights", "seats", "routes")]
            if None in counts or counts[1] > counts[0]:
                return None
            cities = []
            for city in (day.get("cities") if isinstance(day.get("cities"), list) else [])[:80]:
                if not (isinstance(city, dict) and is_code(city.get("origin"))):
                    continue
                flights, seats = _number(city.get("flights"), 1, 1_000_000), _number(city.get("seats"), 0, 1_000_000)
                if flights is not None and seats is not None and seats <= flights:
                    cities.append({"origin": city["origin"], "flights": int(flights), "seats": int(seats)})
            days.append({"date": day["date"], "flights": int(counts[0]), "seats": int(counts[1]),
                         "routes": int(counts[2]), "cities": cities})
        checked = score.get("checked_at")
        return {"days": days,
                "checked_at": checked if isinstance(checked, str) and len(checked) <= 40 and parse_iso(checked) else None}

    def _direct_rows(self) -> dict:
        return {(r["origin"], r["destination"]): r for r in self._conn().execute(
            "SELECT origin, destination, seen_at, looked_at, misses FROM direct_routes")}

    def _to_learn(self, s: dict, now: datetime, looking: dict) -> list[tuple[str, str]]:
        """With "nonstop routes only": the routes due one search to find out whether they fly
        nonstop. A city someone is looking at goes first, then routes never looked at ahead
        of ones looked at before, then the routes that matter most."""
        if not s["direct_only"]:
            return []
        routes, _ = self.routes(s["scope"])
        rows = self._direct_rows()
        fresh = iso(now - timedelta(days=DIRECT_DAYS))
        again = [iso(now - timedelta(days=days)) for days in LOOK_AGAIN_DAYS]
        score = self._scorer()
        due = []
        for route in routes:
            row, looked = rows.get(route), 0
            if row is not None:
                if row["seen_at"] and row["seen_at"] >= fresh:
                    continue    # flies nonstop: the ordinary rounds keep it fresh
                if row["looked_at"]:
                    if row["looked_at"] > again[min(max(row["misses"], 1), len(again)) - 1]:
                        continue    # looked not long ago and found none
                    looked = 1
            due.append((route[0] not in looking, looked, -score(route), route))
        due.sort()
        return [route for *_, route in due]

    def direct_view(self, s: dict, now: datetime) -> dict:
        """Where finding the nonstop routes stands, for the chosen cities."""
        routes, _ = self.routes(s["scope"])
        rows = self._direct_rows()
        fresh = iso(now - timedelta(days=DIRECT_DAYS))
        known = unknown = none = 0
        for route in routes:
            row = rows.get(route)
            if row is not None and row["seen_at"] and row["seen_at"] >= fresh:
                known += 1
            elif row is None or not row["looked_at"]:
                unknown += 1
            else:
                none += 1
        return {"on": bool(s["direct_only"]), "days": DIRECT_DAYS, "every": LEARN_EVERY,
                "routes": len(routes), "known": known, "unknown": unknown, "none": none,
                "due": len(self._to_learn(s, now, {}))}

    def _scorer(self):
        """How much a route matters, as a function of the route: the cities people look up
        most, and the routes that have actually had GoWild seats. Worked out every two minutes."""
        memo = self._memo.get("score")
        if memo and time.monotonic() - memo[0] < 120:
            return memo[1]
        conn = self._conn()
        looks = {r["origin"]: r["n"] for r in conn.execute(
            "SELECT origin, SUM(lookups) AS n FROM usage_daily WHERE day >= ? GROUP BY origin",
            (self.day(-6),))}
        total = sum(looks.values())
        hit_rate = {(r["origin"], r["destination"]): r["hits"] / r["scans"] for r in conn.execute(
            "SELECT origin, destination, scans, hits FROM route_stats WHERE scans >= 3")}

        def size(code):  # bigger for the cities listed first in the app
            return 1.0 / (1.0 + _APP_RANK[code] / 5.0) if code in _APP_RANK else 0.02

        def score(route):
            origin, dest = route
            demand = size(origin)
            if total >= 20:  # enough real use to go by
                demand = 0.25 * size(origin) + 4.0 * looks.get(origin, 0) / total
            return demand * math.sqrt(size(dest)) * (1.0 + 2.0 * hit_rate.get(route, 0.0))

        self._memo["score"] = (time.monotonic(), score)
        return score

    def popular(self, settings: dict | None = None, routes: list | None = None) -> list[tuple[str, str]]:
        """The routes worth re-checking most often, out of the ones the scanner covers."""
        s = settings or self.settings()
        count = s["popular_routes"]
        if count <= 0:
            return []
        if routes is None:
            routes = self.covered(s)
        key = (count, s["scope"], bool(s["direct_only"]), len(routes))
        memo = self._memo.get("popular")
        if memo and memo[0] == key and time.monotonic() - memo[1] < 120:
            return memo[2]
        score = self._scorer()
        ranked = sorted(routes, key=lambda r: (-score(r), r))[:count]
        self._memo["popular"] = (key, time.monotonic(), ranked)
        return ranked

    # ── deciding what to scan next ──────────────────────────────────────────

    def _attempts(self, dates: list[str]) -> dict:
        rows = self._conn().execute(
            "SELECT origin, destination, date, attempted_at, status, flights, leased_at "
            "FROM scan_attempts WHERE date IN (?, ?)", (dates[0], dates[1]))
        return {(r["origin"], r["destination"], r["date"]): r for r in rows}

    def looking_at(self, now: datetime | None = None) -> dict:
        """Departure cities someone looked up in the app within the last hour, and when."""
        cutoff = iso((now or self.now()) - timedelta(minutes=INTEREST_MINUTES))
        return {r["origin"]: r["at"] for r in self._conn().execute(
            "SELECT origin, at FROM city_interest WHERE at >= ?", (cutoff,))}

    def rechecking(self, origin: str) -> bool:
        """Is a scanner at work right now with this city near the front of its line?
        True only when someone looked the city up in the last hour, the scanner is switched
        on and not paused, it covers this city, and it has been heard from in the last minutes."""
        now = self.now()
        if origin not in self.looking_at(now):
            return False
        if self.mirror:
            scan = self._meta_get("mirror_scan") or {}
            told = parse_iso(scan.get("at"))
            return bool(scan.get("active") and told
                        and now - told <= timedelta(minutes=MIRROR_FRESH_MINUTES)
                        and origin in (scan.get("cities") or []))
        s = self.settings()
        if not s["scanner_enabled"] or self.pause_state()["paused"]:
            return False
        seen = parse_iso((self._meta_get("worker_seen") or {}).get("at"))
        if not seen or now - seen > timedelta(minutes=3):
            return False
        return any(o == origin for o, _ in self.routes(s["scope"])[0])

    def _tiers(self, s: dict, now: datetime):
        """The routes to cover, split three ways: the popular ones, the other routes from
        cities someone is looking at, and everything else."""
        routes = self.covered(s, now)
        popular = self.popular(s, routes)
        popular_set = set(popular)
        looking = self.looking_at(now)
        wanted = [r for r in routes if r not in popular_set and r[0] in looking]
        rest = [r for r in routes if r not in popular_set and r[0] not in looking]
        return popular, wanted, rest

    def _due(self, s: dict, now: datetime):
        """Searches that are overdue, most overdue first: (popular routes, other routes from
        cities someone is looking at, everything else), and then the routes due one search to
        find out whether they fly nonstop."""
        dates = [self.day(0), self.day(1)]
        attempts = self._attempts(dates)
        lease_cutoff = iso(now - timedelta(minutes=LEASE_MINUTES))
        popular, wanted, rest = self._tiers(s, now)

        def overdue(route_list, minutes):
            cutoff = iso(now - timedelta(minutes=minutes))
            found = []
            for index, (origin, dest) in enumerate(route_list):
                for date in dates:
                    row = attempts.get((origin, dest, date))
                    last = ""
                    if row is not None:
                        if row["leased_at"] and row["leased_at"] > lease_cutoff:
                            continue  # another scanner is on it
                        last = row["attempted_at"] or ""
                    if last < cutoff:
                        found.append((last, index, date, origin, dest))
            found.sort()
            return [(origin, dest, date) for _, _, date, origin, dest in found]

        # Finding out takes one search, for tomorrow. One that failed is not tried again
        # for an hour, so a route that will not load cannot hold up the others.
        learn, tried = [], iso(now - timedelta(minutes=max(60, s["all_minutes"])))
        for origin, dest in self._to_learn(s, now, self.looking_at(now)):
            row = attempts.get((origin, dest, dates[1]))
            if row is not None and ((row["leased_at"] and row["leased_at"] > lease_cutoff)
                                    or (row["attempted_at"] or "") >= tried):
                continue
            learn.append((origin, dest, dates[1]))

        return (overdue(popular, s["popular_minutes"]),
                overdue(wanted, s["all_minutes"]),
                overdue(rest, s["all_minutes"]),
                learn)

    def _pick_slow(self, s: dict, now: datetime):
        """The one search worth most right now, for when the speed limit is on. There is no
        keeping up with every target then, and always taking a popular route would mean the
        others are never reached. So each route is worth the time it has waited, times how much
        it matters: popular ones come round three times as often, those from a city someone is
        looking at four times, and every route gets its turn. A city with nothing to show comes
        before more from a city that has some: an empty page is the worst a visitor can get.

        Nothing is spent on a day that has no more to give: when every nonstop flight listed
        for it has left, or the page listed none at all."""
        dates = [self.day(0), self.day(1)]
        conn, attempts = self._conn(), self._attempts(dates)
        lease_cutoff = iso(now - timedelta(minutes=LEASE_MINUTES))
        evening = (now + timedelta(minutes=self._clock_offset())).hour >= EVENING_HOUR
        last_leaves: dict = {}
        for r in conn.execute("SELECT origin, destination, date, departure_utc FROM direct_flights "
                              "WHERE date IN (?, ?)", (dates[0], dates[1])):
            key, leaves = (r["origin"], r["destination"], r["date"]), parse_iso(r["departure_utc"])
            # A flight with no usable time counts as still to come.
            last_leaves[key] = max(last_leaves.get(key, now), leaves or now + timedelta(days=2))
        # Before this the scanner did not pass on what it had listed, so "none" means nothing.
        listing_since = parse_iso(conn.execute("SELECT MIN(seen_at) FROM direct_flights").fetchone()[0])
        fresh = now - timedelta(minutes=s["max_age_minutes"])
        covered = {(origin, date) for (origin, _, date), row in attempts.items()
                   if row["status"] == "ok" and (parse_iso(row["attempted_at"]) or fresh) > fresh}
        looking, best = self.looking_at(now), None
        for tier, routes in zip(("popular", "wanted", "all"), self._tiers(s, now)):
            minimum = s["popular_minutes"] if tier == "popular" else s["all_minutes"]
            for index, (origin, dest) in enumerate(routes):
                weight = max(SLOW_WEIGHTS[tier], SLOW_WEIGHTS["wanted"] if origin in looking else 0)
                for date in dates:
                    key, row = (origin, dest, date), attempts.get((origin, dest, date))
                    if row is not None and row["leased_at"] and row["leased_at"] > lease_cutoff:
                        continue                     # another scanner is on it
                    last = parse_iso(row["attempted_at"]) if row is not None else None
                    if last is not None:
                        if now - last < timedelta(minutes=minimum):
                            continue
                        listed = last_leaves.get(key)
                        if row["status"] == "ok" and (listed <= now if listed is not None else
                                                      listing_since is not None and last >= listing_since):
                            continue                 # no more nonstop flights that day
                    waited = SLOW_NEVER_HOURS if last is None else min(SLOW_NEVER_HOURS, (now - last).total_seconds() / 3600)
                    worth = (waited * weight * (1 if (origin, date) in covered else SLOW_FIRST_LOOK)
                             * (EVENING_SHARE if evening and date == dates[0] else 1))
                    if best is None or worth > best[0]:
                        best = (worth, (origin, dest, date), tier)
        return None if best is None else (best[1], best[2])

    def pause_state(self) -> dict:
        until = parse_iso(self._meta_get("pause_until"))
        paused = bool(until and until > self.now())
        return {
            "paused": paused,
            "until": iso(until) if paused else None,
            "kind": self._meta_get("trouble_kind") if paused else None,
            "streak": self._meta_get("trouble_streak", 0),
        }

    def resume(self):
        self._meta_set("pause_until", None, commit=False)
        self._meta_set("pause_at", iso(self.now()), commit=False)
        self._meta_set("trouble_streak", 0)
        self.log("scanner", "Pause cleared by hand")

    def next_batch(self, worker: str, capacity: int, allow_guess: bool = False) -> dict:
        """What one scanner should search now. Empty `routes` means wait `wait` seconds.

        `need_markets` asks the scanner to fetch Frontier's route list first. Until it
        has (or says it cannot: allow_guess), nothing is handed out, so the scanner
        never wastes searches on city pairs Frontier does not fly."""
        s = self.settings()
        now = self.now()
        self._meta_set("worker_seen", {"id": str(worker)[:60], "at": iso(now)})
        out = {"enabled": bool(s["scanner_enabled"]), "tabs": s["tabs"], "routes": [], "wait": 20}
        if not out["enabled"]:
            return out
        pause = self.pause_state()
        if pause["paused"]:
            remaining = (parse_iso(pause["until"]) - now).total_seconds()
            out.update(paused_until=pause["until"], wait=int(max(5, min(60, remaining))))
            return out
        markets = self.markets_info()
        out["need_markets"] = markets["stale"]
        if markets["count"] == 0 and not allow_guess:
            out["wait"] = 5
            return out

        # The speed limit: one search at a time, the same gap between each.
        limit = int(s["searches_per_hour"] or 0)
        if limit:
            out["tabs"] = 1
            gap = 3600.0 / limit
            last = parse_iso(self._meta_get("limit_last"))
            since = (now - last).total_seconds() if last else None
            if since is not None and 0 <= since < gap:
                out.update(limited=True, wait=int(max(5, min(60, gap - since))))
                return out

        with self._lock:  # two scanners must not be handed the same search
            due_popular, due_wanted, due_rest, due_learn = self._due(s, now)
            n = max(1, min(int(capacity or 1), 60))
            # Searches handed out since the last one spent on finding out about a route.
            others = int(self._meta_get("learn_since", 0) or 0)
            if limit:
                # Someone is looking at a city with no known nonstop route: find one, every other search.
                unknown = (due_learn and due_learn[0][0] in self.looking_at(now)
                           and all(origin != due_learn[0][0] for origin, _ in self.covered(s, now)))
                learn_now = due_learn and others + 1 >= (2 if unknown else LEARN_EVERY)
                pick = None if learn_now else self._pick_slow(s, now)
                take = [pick] if pick else [(route, "learn") for route in due_learn[:1]]
            else:
                # Popular routes go first, but never take the whole batch while anything else
                # is waiting. Then the cities someone is looking at, then the background sweep.
                # Finding out gets its share of the batch, and whatever the others leave over.
                room = n - min(len(due_learn), (others + n) // LEARN_EVERY)
                share = room if not (due_wanted or due_rest) else min(room, max(1, math.ceil(room * 0.6)))
                take = [(r, "popular") for r in due_popular[:share]]
                take += [(r, "wanted") for r in due_wanted[: room - len(take)]]
                take += [(r, "all") for r in due_rest[: room - len(take)]]
                if len(take) < room:
                    take += [(r, "popular") for r in due_popular[share: share + room - len(take)]]
                take += [(r, "learn") for r in due_learn[: n - len(take)]]
            if not take:
                out["wait"] = 10
                return out
            conn = self._conn()
            leased_at = iso(now)
            for (origin, dest, date), _tier in take:
                conn.execute(
                    "INSERT INTO scan_attempts (origin, destination, date, leased_at) "
                    "VALUES (?, ?, ?, ?) ON CONFLICT(origin, destination, date) "
                    "DO UPDATE SET leased_at = excluded.leased_at",
                    (origin, dest, date, leased_at))
            if limit:
                self._meta_set("limit_last", leased_at, commit=False)
            learning = any(tier == "learn" for _, tier in take)
            self._meta_set("learn_since", 0 if learning else min(LEARN_EVERY - 1, others + len(take)),
                           commit=False)
            conn.commit()
        out["routes"] = [{"origin": o, "destination": d, "date": date, "tier": tier}
                         for (o, d, date), tier in take]
        out["wait"] = 0
        return out

    def record_results(self, worker: str, results: list[dict], seconds: float | None = None) -> dict:
        """Take in what a scanner found for the searches it was given."""
        now = iso(self.now())
        conn = self._conn()
        cap = self.fare_cap()
        ok = blocked = errors = skipped = found = 0
        flights, scanned = [], []
        for result in results or []:
            if not isinstance(result, dict):
                continue
            origin = str(result.get("origin", "")).upper()
            dest = str(result.get("destination", "")).upper()
            date = str(result.get("date", ""))[:10]
            if not (is_code(origin) and is_code(dest) and len(date) == 10):
                continue
            status = str(result.get("status", "error"))[:20]
            if status == "skipped":  # handed out but never tried: give it straight back
                skipped += 1
                conn.execute(
                    "UPDATE scan_attempts SET leased_at = NULL "
                    "WHERE origin = ? AND destination = ? AND date = ?", (origin, dest, date))
                continue
            count = 0
            if status == "ok":
                ok += 1
                mine = [f for f in (result.get("flights") or []) if isinstance(f, dict)]
                # Every flight is kept, but only the ones the app shows count as found.
                count = len(mine) if cap is None else sum(1 for f in mine if _fare(f) <= cap)
                found += count
                flights.extend(mine)
                scanned.append({"origin": origin, "destination": dest, "date": date})
                self._learn_direct(conn, now, origin, dest, result, mine)
                self._keep_direct(conn, now, origin, dest, date, result)
                conn.execute(
                    "INSERT INTO route_stats (origin, destination, scans, hits, last_hit_at) "
                    "VALUES (?, ?, 1, ?, ?) ON CONFLICT(origin, destination) DO UPDATE SET "
                    "scans = scans + 1, hits = hits + excluded.hits, "
                    "last_hit_at = COALESCE(excluded.last_hit_at, last_hit_at)",
                    (origin, dest, 1 if count else 0, now if count else None))
            elif status == "blocked":
                blocked += 1
            else:
                errors += 1
            conn.execute(
                "INSERT INTO scan_attempts (origin, destination, date, attempted_at, status, flights, leased_at) "
                "VALUES (?, ?, ?, ?, ?, ?, NULL) ON CONFLICT(origin, destination, date) DO UPDATE SET "
                "attempted_at = excluded.attempted_at, status = excluded.status, "
                "flights = excluded.flights, leased_at = NULL",
                (origin, dest, date, now, status, count))
        searches = ok + blocked + errors
        if searches:
            conn.execute(
                "INSERT INTO scan_batches (at, worker, searches, ok, blocked, errors, flights, seconds) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (now, str(worker)[:60], searches, ok, blocked, errors, found,
                 float(seconds) if seconds else None))
            conn.execute("DELETE FROM scan_batches WHERE id <= (SELECT MAX(id) FROM scan_batches) - 5000")
        conn.commit()
        if scanned:
            self.cache.store_flights(flights, scanned_routes=scanned)
            self._memo.pop("scorecard", None)
        if searches:
            self._after_batch(ok, blocked, errors)
        return {"stored": found, "ok": ok, "blocked": blocked, "errors": errors, "skipped": skipped}

    def _after_batch(self, ok: int, blocked: int, errors: int):
        """Back off when Frontier's site turns the scanner away or stops making sense."""
        if blocked == 0 and ok > 0:
            if self._meta_get("trouble_streak", 0):
                self._meta_set("pause_at", iso(self.now()), commit=False)
                self._meta_set("trouble_streak", 0)
            return
        if blocked == 0 and errors == 0:
            return
        streak = int(self._meta_get("trouble_streak", 0)) + 1
        self._meta_set("trouble_streak", streak, commit=False)
        self._meta_set("pause_at", iso(self.now()), commit=False)
        kind = "blocked" if blocked else "errors"
        if kind == "errors" and streak < 3:  # a couple of failed searches is not a pattern yet
            self._conn().commit()
            return
        minutes = PAUSE_STEPS[min(streak, len(PAUSE_STEPS)) - 1]
        self._meta_set("pause_until", iso(self.now() + timedelta(minutes=minutes)), commit=False)
        self._meta_set("trouble_kind", kind)
        why = ("Frontier's site refused a search (bot check)" if blocked
               else "searches kept failing")
        self.log("scanner", f"Paused {minutes} min: {why}")

    def record_legacy_submit(self, worker: str, flights: list, scanned_routes: list):
        """Count a submission from the older scanners (GitHub Actions, Raspberry Pi)."""
        now = iso(self.now())
        conn = self._conn()
        per_route: dict = {}
        for f in flights or []:
            if isinstance(f, dict):
                key = (f.get("origin"), f.get("destination"), str(f.get("date", ""))[:10])
                per_route[key] = per_route.get(key, 0) + 1
        routes = {(r.get("origin"), r.get("destination"), str(r.get("date", ""))[:10])
                  for r in scanned_routes or [] if isinstance(r, dict)} | set(per_route)
        routes = {r for r in routes if is_code(r[0]) and is_code(r[1]) and len(r[2]) == 10}
        for origin, dest, date in routes:
            conn.execute(
                "INSERT INTO scan_attempts (origin, destination, date, attempted_at, status, flights, leased_at) "
                "VALUES (?, ?, ?, ?, 'ok', ?, NULL) ON CONFLICT(origin, destination, date) DO UPDATE SET "
                "attempted_at = excluded.attempted_at, status = 'ok', flights = excluded.flights, leased_at = NULL",
                (origin, dest, date, now, per_route.get((origin, dest, date), 0)))
        if routes:
            conn.execute(
                "INSERT INTO scan_batches (at, worker, searches, ok, blocked, errors, flights, seconds) "
                "VALUES (?, ?, ?, ?, 0, 0, ?, NULL)",
                (now, str(worker)[:60], len(routes), len(routes), len(flights or [])))
        conn.commit()

    # ── what the back office shows about the scanner ────────────────────────

    def scanner_view(self) -> dict:
        s = self.settings()
        now = self.now()
        conn = self._conn()
        dates = [self.day(0), self.day(1)]
        attempts = self._attempts(dates)
        routes, guessed = self.routes(s["scope"])
        popular, wanted, everything_else = self._tiers(s, now)
        looking = self.looking_at(now)
        late = 2 * s["all_minutes"]     # "every 30 to 60 minutes": past the 60 it counts as late

        def minutes_since(stamp):
            when = parse_iso(stamp)
            return None if when is None else max(0.0, (now - when).total_seconds() / 60.0)

        def tier(route_list, target):
            cutoff = iso(now - timedelta(minutes=target))
            total = fresh = never = 0
            oldest = None
            for origin, dest in route_list:
                for date in dates:
                    total += 1
                    row = attempts.get((origin, dest, date))
                    last = row["attempted_at"] if row is not None else None
                    if not last:
                        never += 1
                        continue
                    if last >= cutoff:
                        fresh += 1
                    if oldest is None or last < oldest:
                        oldest = last
            return {"routes": len(route_list), "searches": total, "target_minutes": target,
                    "on_time": fresh, "never": never, "oldest_minutes": minutes_since(oldest)}

        tiers = {"popular": tier(popular, s["popular_minutes"]),
                 "wanted": tier(wanted, late),
                 "all": tier(everything_else, s["max_age_minutes"])}

        # Speed and trouble over the last hour.
        hour_ago = iso(now - timedelta(minutes=60))
        last = conn.execute(
            "SELECT COALESCE(SUM(searches), 0) AS searches, COALESCE(SUM(ok), 0) AS ok, "
            "COALESCE(SUM(blocked), 0) AS blocked, COALESCE(SUM(errors), 0) AS errors, "
            "COALESCE(SUM(flights), 0) AS flights, COALESCE(SUM(seconds), 0) AS seconds, "
            "SUM(CASE WHEN seconds IS NOT NULL THEN searches ELSE 0 END) AS timed "
            "FROM scan_batches WHERE at >= ?", (hour_ago,)).fetchone()
        per_minute = None
        if last["seconds"] and last["timed"]:
            per_minute = last["timed"] / (last["seconds"] / 60.0)
        # With a speed limit the pace is the limit, however fast one search runs.
        limit_per_minute = s["searches_per_hour"] / 60.0 if s["searches_per_hour"] else None
        if limit_per_minute and per_minute:
            per_minute = min(per_minute, limit_per_minute)

        # Searches a minute needed to keep the popular routes and the cities being looked at
        # on time. The background sweep gets whatever is left.
        popular_load = 2 * len(popular) / s["popular_minutes"]
        need = popular_load + 2 * len(wanted) / late
        sweep_minutes = None
        if per_minute:
            left = max(per_minute - popular_load, 0.4 * per_minute) - 2 * len(wanted) / s["all_minutes"]
            sweep_minutes = (2 * len(everything_else)) / left if left > 0 else None

        # One line per departure city.
        max_age = iso(now - timedelta(minutes=s["max_age_minutes"]))
        cap = self.fare_cap(s)
        shown = {(r["origin"], r["date"]): r["n"] for r in conn.execute(
            "SELECT origin, date, COUNT(*) AS n FROM flights WHERE date IN (?, ?) AND scanned_at > ? "
            "AND (? IS NULL OR gowild_fare <= ?) GROUP BY origin, date",
            (dates[0], dates[1], max_age, cap, cap))}
        all_cutoff = iso(now - timedelta(minutes=late))
        kept = set(popular) | set(wanted) | set(everything_else)   # the routes the scanner keeps fresh
        cities: dict = {}
        for origin, dest in routes:
            city = cities.setdefault(origin, {"origin": origin, "routes": 0, "searches": 0,
                                              "on_time": 0, "never": 0, "newest": None})
            if (origin, dest) not in kept:
                continue
            city["routes"] += 1
            for date in dates:
                city["searches"] += 1
                row = attempts.get((origin, dest, date))
                stamp = row["attempted_at"] if row is not None else None
                if not stamp:
                    city["never"] += 1
                    continue
                if stamp >= all_cutoff:
                    city["on_time"] += 1
                if city["newest"] is None or stamp > city["newest"]:
                    city["newest"] = stamp
        city_rows = []
        for city in cities.values():
            city["newest_minutes"] = minutes_since(city.pop("newest"))
            city["flights_today"] = shown.get((city["origin"], dates[0]), 0)
            city["flights_tomorrow"] = shown.get((city["origin"], dates[1]), 0)
            city["looking"] = city["origin"] in looking
            city_rows.append(city)
        city_rows.sort(key=lambda c: (_APP_RANK.get(c["origin"], 999), c["origin"]))

        seen = self._meta_get("worker_seen") or {}
        return {
            "enabled": bool(s["scanner_enabled"]),
            "pause": self.pause_state(),
            "worker": {"id": seen.get("id"), "seconds_ago": (
                None if not seen.get("at") else
                max(0, int((now - parse_iso(seen["at"])).total_seconds())))},
            "dates": dates,
            "markets": {**self.markets_info(), "guessed": guessed},
            "scope_routes": {name: len(self.routes(name)[0]) for name in ("top", "app", "network")},
            "direct": self.direct_view(s, now),
            "score": self.scorecard(),
            "backups": self.standby_view(),
            "tiers": tiers,
            "hour": {"searches": last["searches"], "ok": last["ok"], "blocked": last["blocked"],
                     "errors": last["errors"], "flights": last["flights"]},
            "per_minute": per_minute,
            "limit_per_minute": limit_per_minute,
            "hours": [dict(r) for r in conn.execute(
                "SELECT substr(at, 1, 13) AS hour, SUM(searches) AS searches, SUM(ok) AS ok, "
                "SUM(blocked) AS blocked, SUM(errors) AS errors, SUM(flights) AS flights "
                "FROM scan_batches WHERE at >= ? GROUP BY substr(at, 1, 13) ORDER BY hour DESC",
                (iso(now - timedelta(hours=24)),))],
            "needed_per_minute": need,
            "sweep_minutes": sweep_minutes,
            "popular": [f"{o}-{d}" for o, d in popular],
            "looking": sorted(({"origin": o, "minutes_ago": minutes_since(at)} for o, at in looking.items()),
                              key=lambda c: (c["minutes_ago"], c["origin"])),
            "interest_minutes": INTEREST_MINUTES,
            "cities": city_rows,
            "flights_shown": {"today": sum(v for (o, d), v in shown.items() if d == dates[0]),
                              "tomorrow": sum(v for (o, d), v in shown.items() if d == dates[1])},
            "batches": [dict(r) for r in conn.execute(
                "SELECT at, worker, searches, ok, blocked, errors, flights, seconds "
                "FROM scan_batches ORDER BY id DESC LIMIT 12")],
        }

    def prune(self):
        """Drop detail nobody needs any more."""
        conn = self._conn()
        conn.execute("DELETE FROM scan_attempts WHERE date < ?", (self.day(-1),))
        conn.execute("DELETE FROM direct_flights WHERE date < ?", (self.day(-1),))
        conn.execute("DELETE FROM device_days WHERE day < ?", (self.day(-400),))
        conn.execute("DELETE FROM usage_daily WHERE day < ?", (self.day(-400),))
        conn.execute("DELETE FROM events_daily WHERE day < ?", (self.day(-400),))
        conn.execute("DELETE FROM mirror_seen WHERE day < ?", (self.day(-3),))
        conn.commit()

    # ── the public copy ───────────────────────────────────────────────────────
    #
    # Private server                carrier (on the scanning PC)             public copy
    #   mirror_export()   ──────►   hands it over unchanged     ──────►   mirror_apply()
    #   mirror_usage()    ◄──────   brings the reply back       ◄──────   (its return value)
    #
    # The two servers never connect to each other. Flights go out as "routes checked since
    # change number N"; usage comes back as running totals per day, and the private server
    # adds only what it has not counted yet.

    def dataset_id(self) -> str:
        """Names this server's flight list. A new database gets a new name, which tells a
        public copy that its change number no longer means anything and it must start over."""
        conn = self._conn()
        conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('dataset_id', ?)",
                     (json.dumps(secrets.token_hex(8)),))
        conn.commit()
        return self._meta_get("dataset_id")

    def _clock_offset(self) -> int:
        """This server's clock, in minutes from UTC. On a backup, home's clock."""
        if self._utc_offset is not None:
            return self._utc_offset
        offset = datetime.now().astimezone().utcoffset()
        return int(offset.total_seconds() // 60) if offset is not None else 0

    def _take_clock(self, offset) -> None:
        if (isinstance(offset, int) and not isinstance(offset, bool) and -840 <= offset <= 840
                and offset != self._utc_offset):
            self._utc_offset = offset
            self._meta_set("mirror_clock", {"utc_offset": offset})

    def mirror_export(self, after=0, dataset: str = "", limit=400) -> dict:
        """Private server: what a public copy needs, given the change number it has reached."""
        s, now = self.settings(), self.now()
        cap = self.fare_cap(s)
        # The cap is part of the list's name: change it and every public copy starts over,
        # so flights it should no longer show are gone from there too.
        mine = self.dataset_id() + (f"-f{int(cap)}" if cap is not None else "")
        try:
            after, limit = max(0, int(after or 0)), int(limit or 400)
        except (TypeError, ValueError):
            after, limit = 0, 400
        reset = after == 0 or dataset != mine
        out = self.cache.changes_since(0 if reset else after, limit, max_fare=cap)
        seen = parse_iso((self._meta_get("worker_seen") or {}).get("at"))
        active = bool(s["scanner_enabled"] and not self.pause_state()["paused"]
                      and seen and now - seen <= timedelta(minutes=3))
        out.update({
            "dataset": mine, "after": 0 if reset else after, "reset": reset,
            "settings": {key: s[key] for key in MIRROR_SETTINGS},
            "clock": {"utc_offset": self._clock_offset()},
            "scan": {"active": active,
                     "cities": sorted({origin for origin, _ in self.routes(s["scope"])[0]})},
            "score": {key: value for key, value in self.scorecard().items() if key in ("days", "checked_at")},
        })
        return out

    def _may_feed(self, place: int) -> bool:
        """Public copy: may the backup at this place in line feed it now? Only while home and
        every backup ahead of it are quiet. A pause or a switched-off scanner is not quiet:
        home goes on feeding through both, so a backup never steps in because of one."""
        now = self.now()
        self._first_asked = self._first_asked or now
        heard = self._meta_get("mirror_heard") or {}
        for ahead in range(place):
            at = parse_iso(heard.get(str(ahead)))
            since, wait = ((at, STANDBY_QUIET_MINUTES) if at is not None
                           else (self._first_asked, STANDBY_RESTART_MINUTES))
            if now - since < timedelta(minutes=wait):
                return False
        return True

    def _note_heard(self, place: int):
        heard = self._meta_get("mirror_heard") or {}
        heard[str(place)] = iso(self.now())
        self._meta_set("mirror_heard", heard)

    def mirror_apply(self, payload, place: int = 0) -> dict:
        """Public copy: store what the carrier brought, then say where this copy stands and
        hand back the usage gathered here. An empty payload just asks where it stands.

        `place` is who is asking, by the key they used: 0 is home, 1 and up are the backups
        in line. `duty` in the answer tells a backup whether the job is its own right now;
        what it brings is ignored when it is not. Home is always listened to, so it has the
        job back the moment it returns."""
        payload = payload if isinstance(payload, dict) else {}
        brings = isinstance(payload.get("scan"), dict)
        if place:
            self._note_heard(place)          # a backup that asks is there, and ahead of the next one
            if not self._may_feed(place):
                return {**self.mirror_state(), "usage": {}, "duty": False}
        elif brings:
            self._note_heard(0)              # home only counts as heard when it brings something
        if brings and self._meta_get("mirror_by", 0) != place:
            self._meta_set("mirror_by", place)
        applied = False
        with self._lock:
            routes, dataset = payload.get("routes"), payload.get("dataset")
            if isinstance(routes, list) and isinstance(dataset, str) and 0 < len(dataset) <= 64:
                reset = payload.get("reset") is True
                in_step = (payload.get("after") == int(self._meta_get("mirror_cursor", 0))
                           and dataset == self._meta_get("mirror_dataset", ""))
                cursor = payload.get("cursor")
                if (reset or in_step) and isinstance(cursor, int) and not isinstance(cursor, bool):
                    self.cache.apply_changes(self._clean_routes(routes), reset=reset)
                    self._meta_set("mirror_dataset", dataset, commit=False)
                    self._meta_set("mirror_cursor", max(0, cursor))
                    applied = True
            self._mirror_take_settings(payload.get("settings"))
            clock, scan = payload.get("clock"), payload.get("scan")
            if isinstance(clock, dict):
                self._take_clock(clock.get("utc_offset"))
            score = self._clean_score(payload.get("score"))
            if score is not None:
                self._meta_set("mirror_score", {**score, "at": iso(self.now())})
                self._memo.pop("scorecard", None)
            if isinstance(scan, dict):
                cities = scan.get("cities")
                self._meta_set("mirror_scan", {
                    "active": scan.get("active") is True,
                    "cities": [c for c in cities if is_code(c)][:400] if isinstance(cities, list) else [],
                    "at": iso(self.now()),
                })
        state = {**self.mirror_state(applied), "duty": True}
        if place:
            state["usage"] = {}              # the people counts are for home only
        return state

    @staticmethod
    def _clean_routes(routes: list) -> list[dict]:
        """Keep only well-formed routes from what was handed over."""
        clean = []
        for route in routes[:5000]:
            if not isinstance(route, dict):
                continue
            at = route.get("scanned_at")
            if not (is_code(route.get("origin")) and is_code(route.get("destination"))
                    and is_day(route.get("date")) and isinstance(at, str) and len(at) <= 40
                    and parse_iso(at)):
                continue
            flights = route.get("flights")
            clean.append({
                "origin": route["origin"], "destination": route["destination"],
                "date": route["date"], "scanned_at": at,
                "flights": [clean_flight(f) for f in (flights if isinstance(flights, list) else [])[:200]
                            if isinstance(f, dict)],
            })
        return clean

    def _mirror_take_settings(self, settings):
        """Public copy: follow the private server on the few settings the app itself shows."""
        if not isinstance(settings, dict):
            return
        current = self.settings()
        changes = {key: settings[key] for key in MIRROR_SETTINGS
                   if key in settings and settings[key] != current[key]}
        if changes:
            try:
                self.update_settings(changes)
            except ValueError:
                pass   # a value this copy does not accept: keep what it has

    def mirror_state(self, applied: bool = False) -> dict:
        """Public copy: the change number reached, and running usage totals for the last days.
        `epoch` names this copy's counters; it changes when they start again from zero."""
        conn = self._conn()
        conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('mirror_epoch', ?)",
                     (json.dumps(secrets.token_hex(8)),))
        conn.commit()
        usage = {}
        for back in range(MIRROR_USAGE_DAYS):
            day = self.day(-back)
            part = {
                "lookups": {r["origin"]: r["lookups"] for r in conn.execute(
                    "SELECT origin, lookups FROM usage_daily WHERE day = ?", (day,))},
                "devices": {r["device"]: r["lookups"] for r in conn.execute(
                    "SELECT device, lookups FROM device_days WHERE day = ? "
                    "ORDER BY lookups DESC, device LIMIT ?", (day, MIRROR_MAX_DEVICES))},
                "events": {r["kind"]: r["n"] for r in conn.execute(
                    "SELECT kind, n FROM events_daily WHERE day = ?", (day,))},
            }
            if any(part.values()):
                usage[day] = part
        return {
            "epoch": self._meta_get("mirror_epoch"),
            "dataset": self._meta_get("mirror_dataset", ""),
            "cursor": int(self._meta_get("mirror_cursor", 0)),
            "applied": applied,
            "usage": usage,
            "looking": self.looking_at(),
        }

    def public_copy_view(self) -> dict:
        """Private server: how long ago the carrier last finished a trip to a public copy.
        None when no public copy has ever been fed from here."""
        at = parse_iso((self._meta_get("carrier_seen") or {}).get("at"))
        return {"seconds_ago": None if not at else max(0, int((self.now() - at).total_seconds()))}

    def mirror_health(self) -> dict:
        """Public copy: when it last heard from the carrier, and how much it holds."""
        return {"synced_at": (self._meta_get("mirror_scan") or {}).get("at"),
                "routes": self.cache.route_count(),
                "fed_by": "backup" if self._meta_get("mirror_by", 0) else "home"}

    def mirror_usage(self, source: str, usage, looking=None) -> dict:
        """Private server: add what people did on a public copy to the counts kept here.
        The copy reports running totals; this remembers the last total seen from each copy
        (`source` is its epoch), so the same report arriving twice adds nothing."""
        source = str(source or "")
        if not (0 < len(source) <= 40 and all(c.isalnum() or c in "-_" for c in source)):
            raise ValueError("Unknown source")
        conn = self._conn()
        oldest, newest = self.day(-2), self.day(1)
        checks = {"lookups": lambda k: k in _APP_RANK, "devices": is_device,
                  "events": lambda k: k in EVENT_KINDS}
        writes = {
            "lookups": "INSERT INTO usage_daily (day, origin, lookups) VALUES (?, ?, ?) "
                       "ON CONFLICT(day, origin) DO UPDATE SET lookups = lookups + excluded.lookups",
            "devices": "INSERT INTO device_days (day, device, lookups) VALUES (?, ?, ?) "
                       "ON CONFLICT(day, device) DO UPDATE SET lookups = lookups + excluded.lookups",
            "events": "INSERT INTO events_daily (day, kind, n) VALUES (?, ?, ?) "
                      "ON CONFLICT(day, kind) DO UPDATE SET n = n + excluded.n",
        }
        added = {kind: 0 for kind in writes}
        rows = 0
        with self._lock:
            seen = {(r["kind"], r["day"], r["key"]): r["n"] for r in conn.execute(
                "SELECT kind, day, key, n FROM mirror_seen WHERE source = ? AND day >= ?",
                (source, oldest))}
            for day, parts in (usage if isinstance(usage, dict) else {}).items():
                if not (is_day(day) and oldest <= day <= newest and isinstance(parts, dict)):
                    continue
                for kind, valid in checks.items():
                    counts = parts.get(kind)
                    for key, n in (counts if isinstance(counts, dict) else {}).items():
                        rows += 1
                        if rows > MIRROR_MAX_ROWS:
                            break
                        if not (valid(key) and is_count(n)):
                            continue
                        more = n - seen.get((kind, day, key), 0)
                        if more <= 0:
                            continue
                        conn.execute(writes[kind], (day, key, more))
                        conn.execute(
                            "INSERT INTO mirror_seen (source, kind, day, key, n) VALUES (?, ?, ?, ?, ?) "
                            "ON CONFLICT(source, kind, day, key) DO UPDATE SET n = excluded.n",
                            (source, kind, day, key, n))
                        added[kind] += more
            # Cities people are looking at over there go to the front of the scanner's line here.
            now = self.now()
            cities = 0
            for origin, at in (looking if isinstance(looking, dict) else {}).items():
                when = parse_iso(at) if isinstance(at, str) else None
                if origin not in _APP_RANK or not when:
                    continue
                when = min(when, now)
                if now - when > timedelta(minutes=INTEREST_MINUTES):
                    continue
                conn.execute(
                    "INSERT INTO city_interest (origin, at) VALUES (?, ?) "
                    "ON CONFLICT(origin) DO UPDATE SET at = MAX(at, excluded.at)", (origin, iso(when)))
                cities += 1
            # This report is the last step of the carrier's trip, so the public copy is up to date.
            self._meta_set("carrier_seen", {"at": iso(now)}, commit=False)
            conn.commit()
        return {"lookups": added["lookups"], "device_lookups": added["devices"],
                "events": added["events"], "cities": cities}


# ── signing in to the back office ───────────────────────────────────────────

    # ── backups ──────────────────────────────────────────────────────────────
    #
    # A backup (standby.py) keeps its own copy of this database on another internet line, so
    # it can carry on when home goes dark. The two exchange what they know here. The same
    # rule works in both directions: for each route and day, the newer check wins.

    def handover(self, everything: bool = True) -> dict:
        """What another copy of this server needs to carry on from here: what was found for
        today and tomorrow, what is known about each route, and any pause. With `everything`
        also the settings, Frontier's route list and which cities people look up. Donations,
        the people counts, the activity log and the password are never in it, because a
        backup may stand in a place this server would not."""
        conn, today = self._conn(), self.day(0)
        listed: dict = {}
        for r in conn.execute("SELECT * FROM direct_flights WHERE date >= ?", (today,)):
            listed.setdefault((r["origin"], r["destination"], r["date"]), []).append({name: r[name] for name in (
                "flight_number", "departure_time", "arrival_time", "departure_utc", "duration",
                "gowild_fare", "standard_fare", "seats")})
        routes, after, more = [], 0, True
        while more:
            piece = self.cache.changes_since(after, 2000)
            routes += [r for r in piece["routes"] if r["date"] >= today]
            after, more = piece["cursor"], piece["more"]
        for r in routes:
            r["direct"] = listed.get((r["origin"], r["destination"], r["date"]), [])
        out = {
            "routes": routes,
            "attempts": [list(r) for r in conn.execute(
                "SELECT origin, destination, date, attempted_at, status, flights FROM scan_attempts "
                "WHERE attempted_at IS NOT NULL AND date >= ? ORDER BY origin, destination, date", (today,))],
            "known": [list(r) for r in conn.execute(
                "SELECT origin, destination, seen_at, looked_at, misses FROM direct_routes "
                "ORDER BY origin, destination")],
            "stats": [list(r) for r in conn.execute(
                "SELECT origin, destination, scans, hits, last_hit_at FROM route_stats ORDER BY origin, destination")],
            "pause": {"until": self._meta_get("pause_until"), "kind": self._meta_get("trouble_kind"),
                      "streak": self._meta_get("trouble_streak", 0), "at": self._meta_get("pause_at")},
            "limit_last": self._meta_get("limit_last"),
        }
        if everything:
            to: dict = {}
            for r in conn.execute("SELECT origin, destination FROM markets ORDER BY origin, destination"):
                to.setdefault(r["origin"], []).append(r["destination"])
            out.update({
                "settings": self.settings(),
                "markets": {"at": self._meta_get("markets_at"), "to": to},
                "lookups": [list(r) for r in conn.execute(
                    "SELECT day, origin, lookups FROM usage_daily WHERE day >= ? ORDER BY day, origin",
                    (self.day(-6),))],
                "clock": self._clock_offset(),
            })
        return out

    def take_handover(self, data, everything: bool = False) -> dict:
        """Take in what another copy of this server knows. For each route and day the newer
        check wins, whichever side made it, so nothing is lost and nothing goes backwards.
        With `everything` (a backup copying home) the settings, the route list and any pause
        are followed as they are at home. All of it is checked like anything from outside."""
        data = data if isinstance(data, dict) else {}
        conn, now = self._conn(), self.now()
        latest = now + timedelta(minutes=5)      # a clock that runs ahead must not win for good
        oldest = self.day(-1)

        def when(value):
            at = parse_iso(value) if isinstance(value, str) and len(value) <= 40 else None
            return at if at is not None and at <= latest else None

        def rows(name, width):
            found = data.get(name)
            return [r for r in (found if isinstance(found, list) else [])[:20000]
                    if isinstance(r, list) and len(r) == width and is_code(r[0]) and is_code(r[1])]

        def count(value, most=1_000_000):
            n = _number(value, 0, most)
            return 0 if n is None else int(n)

        with self._lock:
            # The flights, with every nonstop the page listed.
            have = {(r["origin"], r["destination"], r["date"]): parse_iso(r["scanned_at"]) for r in conn.execute(
                "SELECT origin, destination, date, scanned_at FROM scan_log")}
            newer, listed = [], []
            found = data.get("routes")
            for item in (found if isinstance(found, list) else [])[:20000]:
                clean = self._clean_routes([item])
                if not clean or clean[0]["date"] < oldest:
                    continue
                key = (clean[0]["origin"], clean[0]["destination"], clean[0]["date"])
                at, mine = when(clean[0]["scanned_at"]), have.get(key)
                if at is None or (mine is not None and mine >= at):
                    continue
                newer.append(clean[0])
                listed.append((iso(at), *key, item.get("direct")))
            if newer:
                self.cache.apply_changes(newer)  # through the cache's own connection, so before any write here
            for at_text, origin, dest, date, direct in listed:
                self._keep_direct(conn, at_text, origin, dest, date, {"direct": direct})

            # When each route was last tried.
            tried = {(r["origin"], r["destination"], r["date"]): parse_iso(r["attempted_at"]) for r in conn.execute(
                "SELECT origin, destination, date, attempted_at FROM scan_attempts")}
            attempts = 0
            for origin, dest, date, attempted_at, status, flights in rows("attempts", 6):
                at = when(attempted_at)
                if at is None or not is_day(date) or date < oldest:
                    continue
                mine = tried.get((origin, dest, date))
                if mine is not None and mine >= at:
                    continue
                attempts += 1
                conn.execute(
                    "INSERT INTO scan_attempts (origin, destination, date, attempted_at, status, flights) "
                    "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(origin, destination, date) DO UPDATE SET "
                    "attempted_at = excluded.attempted_at, status = excluded.status, flights = excluded.flights",
                    (origin, dest, date, iso(at), str(status or "")[:20], count(flights, 10_000)))

            # Which routes fly nonstop.
            known = self._direct_rows()
            for origin, dest, seen_at, looked_at, misses in rows("known", 5):
                seen, looked = when(seen_at), when(looked_at)
                theirs = max((t for t in (seen, looked) if t is not None), default=None)
                if theirs is None:
                    continue
                r = known.get((origin, dest))
                my_seen, my_looked = (parse_iso(r["seen_at"]), parse_iso(r["looked_at"])) if r else (None, None)
                mine = max((t for t in (my_seen, my_looked) if t is not None), default=None)
                if mine is not None and mine >= theirs:
                    continue
                later = lambda a, b: max((t for t in (a, b) if t is not None), default=None)
                seen, looked = later(seen, my_seen), later(looked, my_looked)
                conn.execute(
                    "INSERT OR REPLACE INTO direct_routes (origin, destination, seen_at, looked_at, misses) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (origin, dest, iso(seen) if seen else None, iso(looked) if looked else None, count(misses, 1000)))

            # How often each route has had a seat.
            stats = {(r["origin"], r["destination"]): (r["scans"], r["hits"]) for r in conn.execute(
                "SELECT origin, destination, scans, hits FROM route_stats")}
            for origin, dest, scans, hits, last_hit_at in rows("stats", 5):
                scans, hits, last = count(scans), count(hits), when(last_hit_at)
                if hits > scans or (scans, hits) <= stats.get((origin, dest), (0, 0)):
                    continue
                conn.execute(
                    "INSERT INTO route_stats (origin, destination, scans, hits, last_hit_at) VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(origin, destination) DO UPDATE SET scans = MAX(scans, excluded.scans), "
                    "hits = MAX(hits, excluded.hits), last_hit_at = COALESCE(excluded.last_hit_at, last_hit_at)",
                    (origin, dest, scans, hits, iso(last) if last else None))

            # A pause, or the end of one: the newest decision counts, wherever it was made.
            pause = data.get("pause") if isinstance(data.get("pause"), dict) else {}
            decided, mine = when(pause.get("at")), parse_iso(self._meta_get("pause_at"))
            if (decided is not None and (mine is None or decided > mine)) or (everything and mine is None and pause):
                until = parse_iso(pause.get("until")) if isinstance(pause.get("until"), str) else None
                if until is not None and until > now + timedelta(days=1):
                    until = None
                self._meta_set("pause_until", iso(until) if until else None, commit=False)
                self._meta_set("trouble_kind", "blocked" if pause.get("kind") == "blocked" else "errors", commit=False)
                self._meta_set("trouble_streak", count(pause.get("streak"), 1000), commit=False)
                if decided is not None:
                    self._meta_set("pause_at", iso(decided), commit=False)

            # The hourly limit counts on from the last search, wherever that was made.
            last, mine = when(data.get("limit_last")), parse_iso(self._meta_get("limit_last"))
            if last is not None and (mine is None or last > mine):
                self._meta_set("limit_last", iso(last), commit=False)
            conn.commit()
        if everything:
            self._follow_home(data)
        self._memo.clear()
        return {"routes": len(newer), "attempts": attempts}

    def _follow_home(self, data: dict):
        """Backup: take over home's settings, route list, look-up counts and clock."""
        self._take_clock(data.get("clock"))
        theirs, current = data.get("settings"), self.settings()
        for key, value in (theirs if isinstance(theirs, dict) else {}).items():
            if key in SETTING_SPECS and value != current[key]:
                try:
                    self.update_settings({key: value})
                except ValueError:
                    pass                         # a value this version does not know: keep what it has
        markets = data.get("markets")
        if isinstance(markets, dict) and isinstance(markets.get("to"), dict):
            at = markets.get("at")
            if isinstance(at, str) and parse_iso(at) and at != self._meta_get("markets_at"):
                try:
                    self.set_markets([{"fromStation": origin, "toStations": to}
                                      for origin, to in markets["to"].items() if isinstance(to, list)])
                    self._meta_set("markets_at", at)
                except ValueError:
                    pass
        lookups = data.get("lookups")
        if isinstance(lookups, list):
            clean = sorted({(r[0], r[1]): (r[0], r[1], r[2]) for r in lookups[:2000]
                            if isinstance(r, list) and len(r) == 3 and is_day(r[0])
                            and r[1] in _APP_RANK and is_count(r[2])}.values())
            conn, first = self._conn(), self.day(-6)
            mine = [tuple(r) for r in conn.execute(
                "SELECT day, origin, lookups FROM usage_daily WHERE day >= ? ORDER BY day, origin", (first,))]
            if clean != mine:
                conn.execute("DELETE FROM usage_daily")
                conn.executemany("INSERT INTO usage_daily (day, origin, lookups) VALUES (?, ?, ?)", clean)
                conn.commit()

    def standby_sync(self, name: str, place: int, body) -> dict:
        """Home: a backup checks in. It hands over anything it found while it was covering,
        and gets a fresh copy of what it needs to carry on from here. The copy is left out
        when the one it has (`have`) is still right."""
        body = body if isinstance(body, dict) else {}
        took = self.take_handover(body["found"]) if isinstance(body.get("found"), dict) else None
        now = self.now()
        state = body.get("state") if isinstance(body.get("state"), dict) else {}
        cover = state.get("cover") if isinstance(state.get("cover"), dict) else {}
        start, end = parse_iso(cover.get("from")) if isinstance(cover.get("from"), str) else None, None
        if start is not None and isinstance(cover.get("to"), str):
            end = parse_iso(cover["to"])
        n = _number(cover.get("searches"), 0, 1_000_000)
        clean = None if start is None else {
            "from": iso(start), "to": iso(end) if end else None, "searches": int(n or 0)}
        known = self._meta_get("standbys") or {}
        before = (known.get(name) or {}).get("cover") or {}
        # The list of backups is public, so the names in it are plain. What the machine calls
        # itself is told here only.
        label = state.get("label") if config.is_standby_name(state.get("label")) else name
        known[name] = {"label": label, "place": place, "at": iso(now), "feeding": state.get("feeding") is True,
                       "searching": state.get("searching") is True, "cover": clean,
                       "browser": state.get("browser") if isinstance(state.get("browser"), bool) else None}
        self._meta_set("standbys", known)
        if clean and clean["to"] and (before.get("from"), before.get("to")) != (clean["from"], clean["to"]):
            local = lambda t: (t + timedelta(minutes=self._clock_offset())).strftime("%b %d %I:%M %p").replace(" 0", " ")
            self.log("backup", f"{label} covered from {local(start)} to {local(end)}: {clean['searches']} "
                               f"{'search' if clean['searches'] == 1 else 'searches'}")
        seen = parse_iso((self._meta_get("worker_seen") or {}).get("at"))
        copy = self.handover()
        digest = hashlib.sha256(json.dumps(copy, sort_keys=True).encode("utf-8")).hexdigest()[:24]
        out = {"digest": digest, "took": took,
               "scanner_quiet_minutes": None if seen is None else max(0, int((now - seen).total_seconds() // 60))}
        if body.get("have") != digest:
            out["copy"] = copy
        return out

    def standby_view(self) -> list[dict]:
        """Home: the backups in line, and what each said when it last checked in."""
        known, now, out = self._meta_get("standbys") or {}, self.now(), []
        for place, (name, _) in enumerate(config.standbys(), 1):
            seen = known.get(name) or {}
            at = parse_iso(seen.get("at"))
            out.append({"name": seen.get("label") or name, "place": place,
                        "seconds_ago": None if at is None else max(0, int((now - at).total_seconds())),
                        "feeding": bool(seen.get("feeding")), "searching": bool(seen.get("searching")),
                        "browser": seen.get("browser"), "cover": seen.get("cover"),
                        "quiet_minutes": STANDBY_QUIET_MINUTES})
        return out


class AuthError(Exception):
    """Something the person signing in should be told."""


def _min_password() -> int:
    """Shortest back office password allowed: 10, unless GOWILD_MIN_PASSWORD says otherwise
    (never under 6). Only lower it where the public cannot reach the back office."""
    try:
        return max(6, min(64, int(os.environ.get("GOWILD_MIN_PASSWORD") or 10)))
    except ValueError:
        return 10


class AdminAuth:
    SESSION_DAYS = 14
    MIN_PASSWORD = _min_password()
    _ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O or 1/I to misread

    def __init__(self):
        self._signed_out: set[str] = set()

    @staticmethod
    def _env_password() -> str:
        return os.environ.get("GOWILD_ADMIN_PASSWORD") or ""

    def managed_by_env(self) -> bool:
        return bool(self._env_password())

    def configured(self) -> bool:
        return bool(self._env_password() or config.load().get("admin_hash"))

    def setup_code(self) -> str | None:
        """The one-time code for choosing the first password, kept in a file on this machine."""
        if self.configured():
            return None
        try:
            code = config.SETUP_CODE_PATH.read_text("utf-8").split()[0]
            if len(code) >= 8:
                return code
        except (FileNotFoundError, IndexError):
            pass
        raw = "".join(secrets.choice(self._ALPHABET) for _ in range(8))
        code = f"{raw[:4]}-{raw[4:]}"
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        config.SETUP_CODE_PATH.write_text(
            code + "\n\nGoWild Scanner back office setup code.\n"
            "Open the back office (/admin), type this code and choose your password.\n"
            "This file is deleted as soon as the password is set.\n", "utf-8")
        return code

    @staticmethod
    def _plain(code: str) -> str:
        return "".join(ch for ch in str(code).upper() if ch.isalnum())

    def create_password(self, code: str, password: str):
        if self.configured():
            raise AuthError("A password is already set. Sign in instead.")
        expected = self.setup_code()
        if not expected or not hmac.compare_digest(self._plain(code), self._plain(expected)):
            raise AuthError("That setup code is not right.")
        self._store(password)
        config.SETUP_CODE_PATH.unlink(missing_ok=True)

    def change_password(self, current: str, new: str):
        if self.managed_by_env():
            raise AuthError("This password is set by the GOWILD_ADMIN_PASSWORD environment variable.")
        if not self.check_password(current):
            raise AuthError("The current password is not right.")
        self._store(new)

    def _store(self, password: str):
        password = str(password or "")
        if len(password) < self.MIN_PASSWORD:
            raise AuthError(f"Use at least {self.MIN_PASSWORD} characters.")
        if len(password) > 200:
            raise AuthError("That password is too long.")
        salt = secrets.token_bytes(16)
        digest = hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
        config.update(admin_hash=f"scrypt$16384$8$1${salt.hex()}${digest.hex()}")

    def check_password(self, password: str) -> bool:
        password = str(password or "")[:200]
        env = self._env_password()
        if env:
            return hmac.compare_digest(hashlib.sha256(password.encode()).digest(),
                                       hashlib.sha256(env.encode()).digest())
        stored = config.load().get("admin_hash", "")
        try:
            scheme, n, r, p, salt, digest = stored.split("$")
            if scheme != "scrypt":
                return False
            got = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt),
                                 n=int(n), r=int(r), p=int(p), dklen=len(digest) // 2)
        except (ValueError, TypeError):
            return False
        return hmac.compare_digest(got, bytes.fromhex(digest))

    def _key(self) -> bytes:
        """Signing key for sessions. It changes when the password does, ending old sessions."""
        cfg = config.load()
        fingerprint = self._env_password() or cfg.get("admin_hash", "")
        return hashlib.sha256((cfg["session_secret"] + "|" + fingerprint).encode()).digest()

    def make_token(self) -> str:
        body = f"{int(time.time()) + self.SESSION_DAYS * 86400}.{secrets.token_urlsafe(9)}"
        return body + "." + hmac.new(self._key(), body.encode(), "sha256").hexdigest()

    def check_token(self, token: str | None) -> bool:
        if not token or not self.configured():
            return False
        try:
            expires, nonce, signature = token.split(".")
            if int(expires) < time.time() or nonce in self._signed_out:
                return False
        except ValueError:
            return False
        expected = hmac.new(self._key(), f"{expires}.{nonce}".encode(), "sha256").hexdigest()
        return hmac.compare_digest(signature, expected)

    def sign_out(self, token: str | None):
        try:
            self._signed_out.add(token.split(".")[1])
        except (AttributeError, IndexError):
            pass


class RateLimiter:
    """Counts recent tries per key, in memory. Enough to slow down guessing."""

    def __init__(self):
        self._tries: dict[str, deque] = {}
        self._lock = threading.Lock()

    def allow(self, key: str, limit: int, window_seconds: int) -> bool:
        now = time.monotonic()
        with self._lock:
            tries = self._tries.setdefault(key, deque())
            while tries and now - tries[0] > window_seconds:
                tries.popleft()
            if len(tries) >= limit:
                return False
            tries.append(now)
            if len(self._tries) > 5000:  # forget idle keys
                for stale in [k for k, v in self._tries.items() if not v or now - v[-1] > 3600]:
                    del self._tries[stale]
            return True


if __name__ == "__main__":
    import sys

    if sys.argv[1:] == ["reset-password"]:
        config.update(admin_hash=None)
        config.SETUP_CODE_PATH.unlink(missing_ok=True)
        AdminAuth().setup_code()
        print("The back office password has been cleared.")
        print(f"A new setup code is in: {config.SETUP_CODE_PATH}")
        print("Open the back office (/admin), type that code and choose a new password.")
    else:
        print("Usage: python backoffice.py reset-password")
