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
import secrets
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

EVENT_KINDS = ("prompt_shown", "donate_click", "prompt_later", "already_donated")

# name: (kind, default, *limits)
SETTING_SPECS = {
    "scanner_enabled": ("bool", False),
    "popular_minutes": ("int", 5, 1, 120),
    "all_minutes": ("int", 30, 5, 1440),
    "popular_routes": ("int", 25, 0, 200),
    "tabs": ("int", 4, 1, 8),
    "scope": ("choice", "app", ("top", "app", "network")),
    "max_age_minutes": ("int", 600, 5, 1440),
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
    "scope": "Routes covered",
    "max_age_minutes": "Minutes a flight stays in the app",
    "donate_url": "Donation link",
    "donate_amount": "Suggested donation",
    "donate_prompt": "Support pop-up",
}

TOP_CITIES = 16            # the ones the app lists as popular
LEASE_MINUTES = 4          # how long a handed-out search is held for the scanner that took it
INTEREST_MINUTES = 60      # a city counts as "being looked at" this long after someone's last lookup

# The public copy (see config.mirror_mode): what travels to it, and what comes back.
MIRROR_SETTINGS = ("max_age_minutes", "donate_url", "donate_amount", "donate_prompt")
MIRROR_USAGE_DAYS = 2      # today's and yesterday's counts travel back to the private server
MIRROR_MAX_DEVICES = 20000  # devices a day it reports; past this somebody is playing games
MIRROR_MAX_ROWS = 60000    # counts the private server reads from one report
MIRROR_FRESH_MINUTES = 5   # how long the public copy trusts "a scanner is at work" unrefreshed
MARKETS_MAX_AGE_HOURS = 24  # refresh Frontier's route list once a day
PAUSE_STEPS = (10, 20, 40, 80, 160, 240)  # minutes to wait after trouble, growing each time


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
                 default_max_age: int | None = None, mirror: bool = False):
        self.mirror = bool(mirror)        # True on the public copy
        self._utc_offset = None           # public copy: the private server's clock, in minutes
        self.cache = cache or FlightCache(db_path)
        self._db_path = str(db_path or config.DB_PATH)
        self._local = threading.local()
        self._lock = threading.Lock()
        self._memo: dict = {}
        self._defaults = {name: spec[1] for name, spec in SETTING_SPECS.items()}
        if default_max_age:
            self._defaults["max_age_minutes"] = max(5, min(1440, int(default_max_age)))
        self._init_db()
        if self.mirror:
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

    def popular(self, settings: dict | None = None) -> list[tuple[str, str]]:
        """The routes worth re-checking most often: the cities people look up most,
        and the routes that have actually had GoWild seats."""
        s = settings or self.settings()
        count = s["popular_routes"]
        if count <= 0:
            return []
        memo = self._memo.get("popular")
        if memo and memo[0] == (count, s["scope"]) and time.monotonic() - memo[1] < 120:
            return memo[2]
        routes, _ = self.routes(s["scope"])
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

        ranked = sorted(routes, key=lambda r: (-score(r), r))[:count]
        self._memo["popular"] = ((count, s["scope"]), time.monotonic(), ranked)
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
        popular = self.popular(s)
        popular_set = set(popular)
        looking = self.looking_at(now)
        routes, _ = self.routes(s["scope"])
        wanted = [r for r in routes if r not in popular_set and r[0] in looking]
        rest = [r for r in routes if r not in popular_set and r[0] not in looking]
        return popular, wanted, rest

    def _due(self, s: dict, now: datetime):
        """Searches that are overdue, most overdue first: (popular routes, other routes from
        cities someone is looking at, everything else)."""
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

        return (overdue(popular, s["popular_minutes"]),
                overdue(wanted, s["all_minutes"]),
                overdue(rest, s["all_minutes"]))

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

        with self._lock:  # two scanners must not be handed the same search
            due_popular, due_wanted, due_rest = self._due(s, now)
            n = max(1, min(int(capacity or 1), 60))
            # Popular routes go first, but never take the whole batch while anything else
            # is waiting. Then the cities someone is looking at, then the background sweep.
            share = n if not (due_wanted or due_rest) else max(1, math.ceil(n * 0.6))
            take = [(r, "popular") for r in due_popular[:share]]
            take += [(r, "wanted") for r in due_wanted[: n - len(take)]]
            take += [(r, "all") for r in due_rest[: n - len(take)]]
            if len(take) < n:
                take += [(r, "popular") for r in due_popular[share: share + n - len(take)]]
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
            conn.commit()
        out["routes"] = [{"origin": o, "destination": d, "date": date, "tier": tier}
                         for (o, d, date), tier in take]
        out["wait"] = 0
        return out

    def record_results(self, worker: str, results: list[dict], seconds: float | None = None) -> dict:
        """Take in what a scanner found for the searches it was given."""
        now = iso(self.now())
        conn = self._conn()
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
                count = len(mine)
                found += count
                flights.extend(mine)
                scanned.append({"origin": origin, "destination": dest, "date": date})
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
        if searches:
            self._after_batch(ok, blocked, errors)
        return {"stored": found, "ok": ok, "blocked": blocked, "errors": errors, "skipped": skipped}

    def _after_batch(self, ok: int, blocked: int, errors: int):
        """Back off when Frontier's site turns the scanner away or stops making sense."""
        if blocked == 0 and ok > 0:
            if self._meta_get("trouble_streak", 0):
                self._meta_set("trouble_streak", 0)
            return
        if blocked == 0 and errors == 0:
            return
        streak = int(self._meta_get("trouble_streak", 0)) + 1
        self._meta_set("trouble_streak", streak, commit=False)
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
        shown = {(r["origin"], r["date"]): r["n"] for r in conn.execute(
            "SELECT origin, date, COUNT(*) AS n FROM flights WHERE date IN (?, ?) AND scanned_at > ? "
            "GROUP BY origin, date", (dates[0], dates[1], max_age))}
        all_cutoff = iso(now - timedelta(minutes=late))
        cities: dict = {}
        for origin, dest in routes:
            city = cities.setdefault(origin, {"origin": origin, "routes": 0, "searches": 0,
                                              "on_time": 0, "never": 0, "newest": None})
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
            "tiers": tiers,
            "hour": {"searches": last["searches"], "ok": last["ok"], "blocked": last["blocked"],
                     "errors": last["errors"], "flights": last["flights"]},
            "per_minute": per_minute,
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

    def mirror_export(self, after=0, dataset: str = "", limit=400) -> dict:
        """Private server: what a public copy needs, given the change number it has reached."""
        mine = self.dataset_id()
        try:
            after, limit = max(0, int(after or 0)), int(limit or 400)
        except (TypeError, ValueError):
            after, limit = 0, 400
        reset = after == 0 or dataset != mine
        out = self.cache.changes_since(0 if reset else after, limit)
        s, now = self.settings(), self.now()
        seen = parse_iso((self._meta_get("worker_seen") or {}).get("at"))
        active = bool(s["scanner_enabled"] and not self.pause_state()["paused"]
                      and seen and now - seen <= timedelta(minutes=3))
        offset = datetime.now().astimezone().utcoffset()
        out.update({
            "dataset": mine, "after": 0 if reset else after, "reset": reset,
            "settings": {key: s[key] for key in MIRROR_SETTINGS},
            "clock": {"utc_offset": int(offset.total_seconds() // 60) if offset is not None else 0},
            "scan": {"active": active,
                     "cities": sorted({origin for origin, _ in self.routes(s["scope"])[0]})},
        })
        return out

    def mirror_apply(self, payload) -> dict:
        """Public copy: store what the carrier brought, then say where this copy stands and
        hand back the usage gathered here. An empty payload just asks where it stands."""
        payload = payload if isinstance(payload, dict) else {}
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
                offset = clock.get("utc_offset")
                if isinstance(offset, int) and not isinstance(offset, bool) and -840 <= offset <= 840:
                    if offset != self._utc_offset:
                        self._utc_offset = offset
                        self._meta_set("mirror_clock", {"utc_offset": offset})
            if isinstance(scan, dict):
                cities = scan.get("cities")
                self._meta_set("mirror_scan", {
                    "active": scan.get("active") is True,
                    "cities": [c for c in cities if is_code(c)][:400] if isinstance(cities, list) else [],
                    "at": iso(self.now()),
                })
        return self.mirror_state(applied)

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
                "routes": self.cache.route_count()}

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
