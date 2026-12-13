#!/usr/bin/env python3
"""
GoWild local scanner: runs on this PC and works for a GoWild Scanner server, which is
usually on this PC too. run_local.py points it at another machine when data/remote.json
names one (for example a Raspberry Pi that serves the public).

It asks the server what to search next (popular routes on a short cycle, every other
route on a longer one, for today and tomorrow), runs those searches with the project's
existing Frontier scanner (actions_scanner.py), and reports what each one found.

It does nothing until the scanner is switched on in the back office. When Frontier's
site turns a search away it stops the batch and the server makes it wait before trying
again; it does not try to get around the block.
"""

import asyncio
import json
import logging
import os
import platform
import time
import urllib.error
import urllib.request
from collections import deque

import config
import actions_scanner as frontier

logger = logging.getLogger("gowild.local")

SERVER = os.environ.get("GOWILD_SERVER", "http://127.0.0.1:8000").rstrip("/")
WORKER_ID = os.environ.get("GOWILD_WORKER_ID") or f"pc-{platform.node().lower() or 'local'}"
MARKETS_URL = "https://booking.flyfrontier.com/Resource/GetMarkets"

SEARCHES_PER_TAB = 3        # searches each tab takes per round, so plans stay current
SEARCH_TIMEOUT = 150        # seconds before one search is given up on
TAB_LIFETIME = 200          # searches before a tab is closed and reopened (keeps memory flat)
IDLE_CLOSE_SECONDS = 120    # close the browser when there has been nothing to do this long


def api(path: str, payload: dict) -> dict:
    request = urllib.request.Request(
        SERVER + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-Worker-Key": config.worker_key()},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read())


def fetch_markets() -> list | None:
    """Frontier's public list of which airports connect to which."""
    try:
        with urllib.request.urlopen(MARKETS_URL, timeout=30) as response:
            data = json.loads(response.read().decode("utf-8-sig"))
        markets = data.get("markets")
        return markets if isinstance(markets, list) and markets else None
    except Exception as e:
        logger.warning("Could not fetch Frontier's route list: %s", e)
        return None


class Scanner:
    """One browser, a few tabs, each working through its share of the searches."""

    def __init__(self):
        self.pw = None
        self.browser = None
        self.ctx = None
        self.tabs: list[dict] = []

    async def _open(self, count: int):
        if self.browser is None:
            from playwright.async_api import async_playwright
            self.pw = await async_playwright().start()
            self.browser = await frontier.launch_browser(self.pw)
            self.ctx = await frontier.new_scan_context(self.browser)
            self.tabs = []
            logger.info("Browser started")
        for tab in self.tabs:
            if tab["searches"] >= TAB_LIFETIME:
                await tab["page"].close()
                tab["page"] = await frontier.new_scan_page(self.ctx)
                tab["searches"] = 0
        while len(self.tabs) < count:
            self.tabs.append({"page": await frontier.new_scan_page(self.ctx), "searches": 0})
        while len(self.tabs) > count:
            await self.tabs.pop()["page"].close()

    async def close(self):
        if self.browser is None:
            return
        try:
            await self.browser.close()
            await self.pw.stop()
        except Exception as e:
            logger.warning("Closing the browser: %s", e)
        self.pw = self.browser = self.ctx = None
        self.tabs = []
        logger.info("Browser closed")

    async def run(self, routes: list[dict], tab_count: int) -> list[dict]:
        await self._open(tab_count)
        queue = deque(routes)
        results: list[dict] = []
        blocked = False

        async def work(tab):
            nonlocal blocked
            while queue and not blocked:
                route = queue.popleft()
                key = {k: route[k] for k in ("origin", "destination", "date")}
                seen = {}   # what the page showed about nonstop flying, when the search works
                try:
                    status, flights, listed = await asyncio.wait_for(
                        frontier.scan_route_detailed(tab["page"], key["origin"], key["destination"],
                                                     key["date"], seen),
                        timeout=SEARCH_TIMEOUT,
                    )
                except asyncio.TimeoutError:
                    status, flights, listed = "error", [], 0
                tab["searches"] += 1
                results.append({**key, "status": status, "flights": flights, "listed": listed,
                                **(seen if status == "ok" else {})})
                if status == "blocked":
                    blocked = True  # every tab shares the connection: stop them all

        await asyncio.gather(*(work(tab) for tab in self.tabs))
        # Anything not tried goes back untouched, so it is not counted as checked.
        results.extend({k: r[k] for k in ("origin", "destination", "date")} | {"status": "skipped"}
                       for r in queue)
        return results


async def main(ask=None):
    """Work for the server until stopped. `ask(path, payload)` is how it is spoken to: over
    the network, or straight to the copy a backup keeps (standby.py)."""
    alone = ask is None
    if alone:
        ask = api
        logger.info("GoWild local scanner starting (worker %s, server %s)", WORKER_ID, SERVER)
    scanner = Scanner()
    capacity = 6
    idle_since = None
    markets_failed = False
    next_markets_try = 0.0
    was_enabled = None

    while True:
        try:
            plan = await asyncio.to_thread(ask, "/api/worker/next", {
                "worker_id": WORKER_ID, "capacity": capacity, "markets_failed": markets_failed,
            })
        except Exception as e:
            logger.warning("Server not reachable (%s); trying again shortly", e)
            await scanner.close()
            await asyncio.sleep(15)
            continue

        enabled = bool(plan.get("enabled"))
        if enabled != was_enabled and alone:
            logger.info("Scanner is switched %s", "ON" if enabled else "OFF (turn it on in the back office)")
            was_enabled = enabled

        if enabled and plan.get("need_markets") and time.time() >= next_markets_try:
            markets = await asyncio.to_thread(fetch_markets)
            markets_failed = True
            if markets:
                try:
                    reply = await asyncio.to_thread(ask, "/api/worker/markets", {"markets": markets})
                    logger.info("Route list sent to the server: %s routes", reply.get("routes"))
                    markets_failed = False
                except Exception as e:
                    logger.warning("Server did not take the route list: %s", e)
            # Once a day is plenty; after a failure, leave it an hour before asking again.
            next_markets_try = time.time() + (3600 if markets_failed else 600)
            continue

        routes = plan.get("routes") or []
        if not routes:
            if plan.get("paused_until"):
                logger.info("Paused until %s", plan["paused_until"])
            idle_since = idle_since or time.time()
            if time.time() - idle_since > IDLE_CLOSE_SECONDS:
                await scanner.close()
            await asyncio.sleep(max(2, min(60, int(plan.get("wait") or 10))))
            continue

        idle_since = None
        tab_count = max(1, min(8, int(plan.get("tabs") or 2)))
        capacity = tab_count * SEARCHES_PER_TAB
        started = time.time()
        try:
            results = await scanner.run(routes, tab_count)
        except Exception:
            logger.exception("This round of searches failed")
            await scanner.close()
            results = [{k: r[k] for k in ("origin", "destination", "date")} | {"status": "error"}
                       for r in routes]
            await asyncio.sleep(10)
        seconds = round(time.time() - started, 1)

        try:
            reply = await asyncio.to_thread(ask, "/api/worker/report", {
                "worker_id": WORKER_ID, "results": results, "seconds": seconds,
            })
            logger.info("Round done in %ss: %s", seconds,
                        {k: reply.get(k) for k in ("ok", "blocked", "errors", "skipped", "stored")})
        except Exception as e:
            logger.warning("Could not report results: %s", e)
            await asyncio.sleep(10)


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
        force=True,
    )
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
