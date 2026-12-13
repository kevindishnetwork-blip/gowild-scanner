"""
The carrier: takes the flight list from the private server out to the public copy, and
brings the usage counts back.

It runs on the PC that does the scanning (run_local.py starts it once a public copy is set
up). Every connection starts from this PC, so the private server and the public copy never
talk to each other, and nothing connects in to this PC.

    python mirror_relay.py                 run until stopped
    python mirror_relay.py --once          one round trip, then say how it went
    python mirror_relay.py --setup URL     choose the public copy and make its key
    python mirror_relay.py --new-key       replace the key (publish the new fingerprint after)

The public copy never holds the key, only its fingerprint (deploy/mirror/relay-key.sha256,
which ships with the code). The key itself stays in data/remote.json on this PC.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import sys
import time
import urllib.error
import urllib.request

import config

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
logger = logging.getLogger("gowild.carrier")

EVERY_SECONDS = 30       # how often the public copy is brought up to date
PIECE = 400              # routes carried per request
MAX_PIECES = 200         # per round; a full list is a few dozen
RETRY_STEPS = (30, 60, 120, 300)
FINGERPRINT_NOTE = (
    "# Fingerprint (SHA-256) of the key the carrier on the scanning PC shows the public copy.\n"
    "# Not a secret: it cannot be turned back into the key, which never leaves that PC.\n"
    "# Made by:  python mirror_relay.py --setup URL   (or --new-key to replace it)\n"
)


class CarrierError(Exception):
    """Something to tell the owner in plain words."""


def post(url: str, payload: dict, headers: dict, timeout: int) -> dict:
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json", "User-Agent": "gowild-carrier/1", **headers})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


def source() -> tuple[str, str]:
    """The private server and its key: another machine (remote.json) or this one."""
    remote = config.remote()
    server = os.environ.get("GOWILD_SERVER") or (remote["server"] if remote else "http://127.0.0.1:8000")
    key = os.environ.get("GOWILD_WORKER_KEY") or (remote["worker_key"] if remote else config.worker_key())
    return server.rstrip("/"), key


class Carrier:
    def __init__(self, server: str, server_key: str, mirror: str, mirror_key: str,
                 piece: int = PIECE, send=post):
        self.server, self.server_key = server.rstrip("/"), server_key
        self.mirror, self.mirror_key = mirror.rstrip("/"), mirror_key
        self.piece, self.send = piece, send
        self.state = None    # where the public copy stands, as it last told us

    def _server(self, path: str, payload: dict) -> dict:
        try:
            return self.send(self.server + path, payload, {"X-Worker-Key": self.server_key}, 30)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise CarrierError("The private server answered 'not found'. It needs the newer "
                                   "version that can hand over its flight list.")
            if e.code == 401:
                raise CarrierError("The private server refused this PC's key.")
            raise CarrierError(f"The private server answered with an error ({e.code}).")
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise CarrierError(f"Could not reach the private server: {getattr(e, 'reason', e)}")

    def _mirror(self, payload: dict) -> dict:
        try:   # a sleeping free host can take a minute to wake up
            return self.send(self.mirror + "/api/mirror/sync", payload,
                             {"X-Mirror-Key": self.mirror_key}, 90)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise CarrierError("The public site answered 'not found': it is not running the "
                                   "public-copy version yet.")
            if e.code == 401:
                raise CarrierError("The public site refused this PC's key. It may still be on an "
                                   "older version, with another fingerprint.")
            raise CarrierError(f"The public site answered with an error ({e.code}).")
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise CarrierError(f"Could not reach the public site: {getattr(e, 'reason', e)}")

    def ask(self) -> dict:
        """Where the public copy stands, without bringing it anything."""
        self.state = None
        self.state = self._mirror({})
        return self.state

    def round_trip(self) -> dict:
        """Bring the public copy up to date and take its usage counts home."""
        try:
            return self._round_trip()
        except Exception:
            self.state = None    # ask the public copy where it stands next time
            raise

    def _round_trip(self) -> dict:
        if self.state is None:
            self.state = self._mirror({})
        routes = flights = misses = 0
        restarted = False
        for _ in range(MAX_PIECES):
            export = self._server("/api/worker/export", {
                "after": self.state["cursor"], "dataset": self.state["dataset"], "limit": self.piece})
            self.state = self._mirror(export)
            if not self.state.get("applied"):
                # The public copy was not where we thought (it restarted, say). It has just
                # told us where it really is, so ask the private server again from there.
                misses += 1
                if misses > 2:
                    raise CarrierError("The public site will not take the flight list.")
                continue
            misses = 0
            restarted = restarted or bool(export.get("reset") and export.get("routes"))
            routes += len(export.get("routes") or [])
            flights += sum(len(r.get("flights") or []) for r in export.get("routes") or [])
            if not export.get("more"):
                break
        counted = self._server("/api/worker/usage", {
            "source": self.state["epoch"], "usage": self.state.get("usage") or {},
            "looking": self.state.get("looking") or {}})
        return {"routes": routes, "flights": flights, "from_scratch": restarted,
                "lookups": counted.get("lookups", 0), "events": counted.get("events", 0),
                "cities": counted.get("cities", 0)}


def describe(result: dict) -> str:
    parts = []
    if result["routes"]:
        what = "the whole list" if result["from_scratch"] else "an update"
        parts.append(f"Sent {what}: {result['routes']} routes, {result['flights']} flights.")
    if result["lookups"] or result["events"]:
        parts.append(f"Counted {result['lookups']} lookups from the public site.")
    return " ".join(parts)


def run(once: bool = False) -> int:
    target = config.mirror_target()
    if not target:
        print("No public copy is set up. Run:  python mirror_relay.py --setup https://your-public-site")
        return 2
    server, server_key = source()
    carrier = Carrier(server, server_key, target["url"], target["key"])
    every = max(10, int(os.environ.get("GOWILD_MIRROR_EVERY") or EVERY_SECONDS))
    logger.info("Carrier started: %s -> %s, every %d s", server, target["url"], every)
    failures, last_note, quiet_since = 0, "", time.monotonic()
    while True:
        try:
            result = carrier.round_trip()
        except CarrierError as e:
            if once:
                print(str(e))
                return 1
            wait = RETRY_STEPS[min(failures, len(RETRY_STEPS) - 1)]
            failures += 1
            if str(e) != last_note or failures in (1, 10, 100):   # say it once, not every minute
                logger.info("%s Will keep trying.", e)
                last_note = str(e)
            time.sleep(wait)
            continue
        if failures:
            logger.info("Connected again.")
        failures, last_note = 0, ""
        note = describe(result)
        if once:
            print(note or "The public copy is already up to date.")
            return 0
        if note:
            logger.info(note)
            quiet_since = time.monotonic()
        elif time.monotonic() - quiet_since > 1800:
            logger.info("Still running. Nothing new in the last half hour.")
            quiet_since = time.monotonic()
        time.sleep(every)


def write_fingerprint(key: str) -> None:
    path = config.MIRROR_KEY_HASH_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(FINGERPRINT_NOTE + config.key_fingerprint(key) + "\n", "utf-8", newline="\n")


def setup(url: str | None, new_key: bool) -> int:
    """Choose the public copy and make sure this PC has a key for it. The key is never shown."""
    if url is not None:
        if not config._usable_url(url):
            print("The address must start with https://")
            return 2
        config.save_mirror(url=url)
    current = config._read_remote()
    if new_key or not current.get("mirror_key"):
        config.save_mirror(key=secrets.token_urlsafe(32))
        print("Made a new key for the public copy. It is kept on this PC, in", config.REMOTE_PATH)
    target = config.mirror_target()
    if not target:
        print("No public copy is chosen yet. Run:  python mirror_relay.py --setup https://your-public-site")
        return 2
    write_fingerprint(target["key"])
    print("Public copy:", target["url"])
    print("Its fingerprint is in", config.MIRROR_KEY_HASH_PATH)
    print("Publish that file with the code (commit and deploy) so the public copy knows this PC.")
    return 0


def main(argv: list[str]) -> int:
    if argv[:1] == ["--setup"] and len(argv) == 2:
        return setup(argv[1], new_key=False)
    if argv == ["--new-key"]:
        return setup(None, new_key=True)
    if argv == ["--once"]:
        return run(once=True)
    if not argv:
        try:
            return run()
        except KeyboardInterrupt:
            return 0
    print(__doc__.strip())
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
