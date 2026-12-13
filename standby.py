#!/usr/bin/env python3
"""
GoWild backup: a small computer somewhere else that carries on when home goes dark.

Home is the server that holds the data and the PC that searches. They share one power line
and one internet line, so one outage stops both. This runs on another line, as one program
with nothing listening for connections, and does three things:

  waits    Every few minutes it takes a copy of what home has: the flights, what is known
           about each route, the settings, any pause.
  covers   When the public site has heard nothing from home for ten minutes, it feeds the
           site from its own copy, and searches if home's scanner has gone quiet too.
  returns  As soon as home feeds the site again it stops, and hands over what it found.

The public site is the referee, because both places can reach it and neither can be mixed up
about it. Only one place works at a time. A backup goes by home's settings and counts on from
home's last search: the same On/Off switch, the same hourly limit, the same pauses. A pause or
a switched-off scanner is not an outage, so it never steps in because of one.

    python standby.py --setup --name NAME --home URL --public URL    make its key
    python standby.py                                                run until stopped
    python standby.py --status                                       what it is doing

--setup prints the fingerprint of its key. That goes into deploy/mirror/standby-keys.sha256,
which home and the public site read, after a plain name like "backup-1". The key stays here,
and so does this machine's own name: only home is told it, for its back office.
"""
import argparse
import asyncio
import json
import logging
import os
import secrets
import sys
import threading
import time
import urllib.error
from datetime import timedelta

import config
import local_scanner
import mirror_relay
from backoffice import STANDBY_QUIET_MINUTES, BackOffice, iso, parse_iso

logger = logging.getLogger("gowild.backup")

SETUP_PATH = config.DATA_DIR / "standby.json"
HERE = "here:"               # the carrier's "private server" is the copy kept by this program
COPY_SECONDS = 300           # how often a fresh copy is taken from home while waiting
WAIT_SECONDS = 60            # how often the public site is asked whether it is our turn
COVER_SECONDS = 30           # how often the public site is fed while covering
DUTY_SECONDS = 180           # searches stop by themselves this long after the last "yes, your turn"
COPY_GOOD_HOURS = 24         # an older copy than this is not worth feeding the public site from


class Standby:
    def __init__(self, office: BackOffice, name: str, key: str, home: str, public: str,
                 send=mirror_relay.post, clock=time.monotonic):
        self.office, self.name, self.key, self.home = office, name, key, home.rstrip("/")
        self.send, self.clock = send, clock
        self.carrier = mirror_relay.Carrier(HERE, "", public, key, send=self._carry)
        self.feeding = False
        self._search_until = None    # searches are handed out until then
        self._copied = None          # when home was last reached, on our clock
        self._have = ""              # which copy of home is held
        self._said = ""
        self._lock = threading.Lock()
        self.browser_ok = None       # did its browser start, the last time it was tried?

    # ── talking to home and to the public site ───────────────────────────────

    def _carry(self, url: str, payload: dict, headers: dict, timeout: int) -> dict:
        """The carrier's requests. The ones meant for the private server are answered here."""
        if url == HERE + "/api/worker/export":
            return self.office.mirror_export(payload.get("after"), payload.get("dataset") or "", payload.get("limit"))
        if url == HERE + "/api/worker/usage":
            # Home counts the people itself when it is back, from the site's own totals. Here
            # only the cities being looked at matter: they go to the front of the line.
            return self.office.mirror_usage(payload["source"], {}, payload["looking"])
        return self.send(url, payload, headers, timeout)

    def exchange(self) -> dict | None:
        """Hand home what was found while covering, and take a fresh copy of what it has.
        None when home cannot be reached; "refused" when it is there but will not have us."""
        with self._lock:
            unsent = self.office._meta_get("standby_unsent", 0)
        body = {"have": self._have, "state": {
            "label": self.name, "feeding": self.feeding, "searching": self.searching(), "browser": self.browser_ok,
            "cover": self.office._meta_get("standby_cover")}}
        if unsent:
            body["found"] = self.office.handover(everything=False)
        try:
            reply = self.send(self.home + "/api/worker/standby", body, {"X-Standby-Key": self.key}, 60)
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 404, 429):
                self._say(f"Home is there but did not let this backup in ({e.code}).")
                return {"refused": True}
            return None                  # the machine answers but the server on it is down
        except (urllib.error.URLError, OSError, ValueError):
            return None
        if unsent:
            with self._lock:             # leave it marked when another search finished meanwhile
                if self.office._meta_get("standby_unsent", 0) == unsent:
                    self.office._meta_set("standby_unsent", 0)
            logger.info("Handed home what was found while covering.")
        if isinstance(reply.get("copy"), dict):
            self.office.take_handover(reply["copy"], everything=True)
            self._have = str(reply.get("digest") or "")
        self.office._meta_set("standby_copied", iso(self.office.now()))
        self._copied = self.clock()
        return reply

    # ── whose turn it is ─────────────────────────────────────────────────────

    def round(self) -> int:
        """One look around. Returns how many seconds to wait before the next."""
        home, asked = None, False
        if (self._copied is None or self.clock() - self._copied >= COPY_SECONDS
                or self.feeding or self.office._meta_get("standby_unsent", 0)):
            home, asked = self.exchange(), True
        try:
            turn = self.carrier.ask().get("duty") is True
        except mirror_relay.CarrierError as e:
            # Without the referee there is no telling whose turn it is, and nobody to feed.
            self._say(str(e))
            self.stand_down("The public site cannot be reached.")
            return WAIT_SECONDS
        if not turn:
            if self.feeding:
                self.stand_down("Home is feeding the public site again.")
                return 5                 # and straight home with what was found
            self._say("Ready. Home is at work.")
            return WAIT_SECONDS
        if not self._worth_feeding():
            self._say("It is our turn, but there is no recent copy of home to carry on from.")
            return WAIT_SECONDS
        if not asked:                    # the freshest copy there is, and is the PC really quiet?
            home = self.exchange()
        self.take_over()
        self._search_until = self.clock() + DUTY_SECONDS if self._home_is_quiet(home) else None
        try:
            self.carrier.round_trip()
        except mirror_relay.CarrierError as e:
            self._say(str(e))
        return COVER_SECONDS

    @staticmethod
    def _home_is_quiet(home: dict | None) -> bool:
        """Is nobody searching at home? When its server answers, it knows how long ago its
        scanner was last heard. A server that refuses us is there, so leave searching to it."""
        if home is None:
            return True
        if home.get("refused"):
            return False
        minutes = home.get("scanner_quiet_minutes")
        return minutes is None or minutes >= STANDBY_QUIET_MINUTES

    def _worth_feeding(self) -> bool:
        cover = self.office._meta_get("standby_cover") or {}
        if cover.get("from") and not cover.get("to"):
            return True                  # in the middle of covering (this program restarted, say)
        copied = parse_iso(self.office._meta_get("standby_copied"))
        return copied is not None and self.office.now() - copied <= timedelta(hours=COPY_GOOD_HOURS)

    def take_over(self):
        if self.feeding:
            return
        self.feeding = True
        cover = self.office._meta_get("standby_cover") or {}
        if not cover.get("from") or cover.get("to"):
            self.office._meta_set("standby_cover", {"from": iso(self.office.now()), "to": None, "searches": 0})
        self._say(f"The public site has heard nothing from home for {STANDBY_QUIET_MINUTES} minutes. Taking over.")

    def stand_down(self, why: str):
        self._search_until = None
        if not self.feeding:
            return
        self.feeding = False
        self._copied = None              # go home on the next round, with the end of this in the report
        with self._lock:
            cover = self.office._meta_get("standby_cover") or {}
            cover["to"] = iso(self.office.now())
            self.office._meta_set("standby_cover", cover)
        self._say(f"{why} Standing down after {cover.get('searches', 0)} searches.")

    def searching(self) -> bool:
        return self._search_until is not None and self.clock() < self._search_until

    def _say(self, text: str):
        """Log a change once, not every minute."""
        if text != self._said:
            self._said = text
            logger.info(text)

    # ── the scanner program asks here for its work ───────────────────────────

    def ask(self, path: str, payload: dict) -> dict:
        if path == "/api/worker/next":
            if not self.searching():
                return {"enabled": self.office.settings()["scanner_enabled"], "routes": [], "wait": 20}
            plan = self.office.next_batch(self.name, 3, allow_guess=False)
            plan["tabs"] = 1             # one page at a time is what a small computer can carry
            return plan
        if path == "/api/worker/markets":
            return {"routes": self.office.set_markets(payload.get("markets") or [])}
        if path == "/api/worker/report":
            with self._lock:
                out = self.office.record_results(self.name, payload.get("results") or [], payload.get("seconds"))
                done = out["ok"] + out["blocked"] + out["errors"]
                if done:
                    self.office._meta_set("standby_unsent", self.office._meta_get("standby_unsent", 0) + done)
                    cover = self.office._meta_get("standby_cover") or {}
                    cover["searches"] = int(cover.get("searches") or 0) + done
                    self.office._meta_set("standby_cover", cover)
            return out
        raise ValueError(f"Nothing here answers {path}")


async def browser_works() -> bool:
    """Can this machine start the browser? Opens an empty page, nothing on the internet."""
    scanner = local_scanner.Scanner()
    try:
        await asyncio.wait_for(scanner._open(1), 180)
        await asyncio.wait_for(scanner.tabs[0]["page"].goto("about:blank"), 60)
        return True
    except Exception as e:
        logger.warning("The browser does not start: %s", str(e).splitlines()[0][:200] if str(e) else type(e).__name__)
        return False
    finally:
        if scanner.browser is not None:
            await scanner.close()
        elif scanner.pw is not None:     # the toolkit came up but the browser did not
            await scanner.pw.stop()


async def run(backup: Standby):
    async def look_around():
        while True:
            try:
                wait = await asyncio.to_thread(backup.round)
            except Exception:
                logger.exception("This round failed")
                await asyncio.to_thread(backup.stand_down, "Something went wrong here.")
                wait = WAIT_SECONDS
            await asyncio.sleep(wait)

    async def tidy_up():
        tried = None
        while True:
            # A backup that cannot search is worth knowing about before it is needed.
            if not backup.feeding and (tried is None or time.monotonic() - tried >= 86000):
                backup.browser_ok, tried = await browser_works(), time.monotonic()
                logger.info("Browser check: %s", "fine" if backup.browser_ok else "FAILED")
            try:
                await asyncio.to_thread(backup.office.cache.cleanup, 24, backup.office.day(-1))
                await asyncio.to_thread(backup.office.prune)
            except Exception:
                logger.exception("Housekeeping failed")
            await asyncio.sleep(3600)

    await asyncio.gather(look_around(), tidy_up(), local_scanner.main(backup.ask))


def load() -> dict | None:
    try:
        cfg = json.loads(SETUP_PATH.read_text("utf-8"))
    except (OSError, ValueError):
        return None
    return cfg if isinstance(cfg, dict) and all(cfg.get(k) for k in ("name", "key", "home", "public")) else None


def setup(name: str, home: str, public: str) -> int:
    if not config.is_standby_name(name):
        print("The name can have letters, digits and dashes only.", file=sys.stderr)
        return 2
    if not (home.startswith("https://") and public.startswith("https://")):
        print("Both addresses must start with https://", file=sys.stderr)
        return 2
    before = load() or {}
    cfg = {"name": name, "key": before.get("key") or secrets.token_urlsafe(32),
           "home": home.rstrip("/"), "public": public.rstrip("/")}
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = SETUP_PATH.with_suffix(".tmp")
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    os.replace(tmp, SETUP_PATH)
    print(config.key_fingerprint(cfg["key"]))
    return 0


def status(cfg: dict) -> int:
    office = BackOffice(standby=True)
    cover = office._meta_get("standby_cover") or {}
    copied = parse_iso(office._meta_get("standby_copied"))
    print(json.dumps({
        "name": cfg["name"], "covering": bool(cover.get("from") and not cover.get("to")), "last_cover": cover or None,
        "copied_minutes_ago": None if copied is None else int((office.now() - copied).total_seconds() // 60),
        "routes_checked_on_file": office.cache.route_count(), "nonstop_routes_known": len(office.direct_pairs()),
        "scanner_switch": office.settings()["scanner_enabled"],
        "searches_per_hour": office.settings()["searches_per_hour"], "pause": office.pause_state()}, indent=2))
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="GoWild backup")
    parser.add_argument("--setup", action="store_true")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--name", default="")
    parser.add_argument("--home", default="")
    parser.add_argument("--public", default="")
    args = parser.parse_args(argv)
    if args.setup:
        return setup(args.name, args.home, args.public)
    cfg = load()
    if not cfg:
        print("Not set up yet. Run:  python standby.py --setup --name NAME --home URL --public URL", file=sys.stderr)
        return 2
    if args.status:
        return status(cfg)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(levelname)s: %(message)s", force=True)
    logger.info("Backup %s starting. Home: %s. Public site: %s.", cfg["name"], cfg["home"], cfg["public"])
    backup = Standby(BackOffice(standby=True), cfg["name"], cfg["key"], cfg["home"], cfg["public"])
    try:
        asyncio.run(run(backup))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
