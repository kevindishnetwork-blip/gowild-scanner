"""
Tests for the back office, the scan schedule and the local scanner's control flow.

Run from the project folder:   .venv\\Scripts\\python -m unittest discover -s tests -v

Nothing here talks to Frontier: the browser is replaced by a fake page.
"""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="gowild-test-")
os.environ["GOWILD_DATA_DIR"] = _TMP
for _name in ("GOWILD_DB_PATH", "GOWILD_ADMIN_PASSWORD", "GOWILD_WORKER_KEY", "GOWILD_CACHE_TTL"):
    os.environ.pop(_name, None)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402
import actions_scanner  # noqa: E402
import local_scanner  # noqa: E402
from backoffice import AdminAuth, AuthError, BackOffice, RateLimiter, parse_iso  # noqa: E402

MARKETS = [
    {"fromStation": "DEN", "toStations": ["LAS", "LAX", "MCO", "XNA"]},
    {"fromStation": "LAX", "toStations": ["DEN", "LAS"]},
    {"fromStation": "LAS", "toStations": ["DEN", "LAX"]},
    {"fromStation": "XNA", "toStations": ["DEN"]},   # not a city the app offers
] + [{"fromStation": "MCO", "toStations": ["DEN", "LAS", "LAX", "ATL", "PHX", "MIA", "DFW", "ORD", "IAH",
                                              "SFO", "SEA", "EWR", "BOS", "DCA", "TPA", "ABQ", "ALB", "AUS",
                                              "BDL", "BNA", "BUF", "BWI", "CLE", "CLT", "CMH", "CUN", "CVG",
                                              "DTW", "FLL", "IND", "JAX", "MCI", "MKE", "MSP", "MSY", "OAK",
                                              "ONT", "PDX", "PHL", "PIT", "RDU", "RSW", "SAN", "SJU", "SLC"]}]


def flight(origin, dest, date, number="F9 100"):
    return {"origin": origin, "destination": dest, "date": date, "flight_number": number,
            "departure_time": "6:00 AM", "arrival_time": "8:00 AM", "gowild_fare": 15.41,
            "stops": 0, "stops_text": "Nonstop"}


class OfficeCase(unittest.TestCase):
    def setUp(self):
        self.db = os.path.join(_TMP, f"t-{self.id().split('.')[-1]}.db")
        self.office = BackOffice(db_path=self.db)
        self.clock = datetime(2026, 12, 13, 18, 0, tzinfo=timezone.utc)
        self.office.now = lambda: self.clock
        self.office.day = lambda offset=0: (datetime(2026, 12, 13) + timedelta(days=offset)).strftime("%Y-%m-%d")

    def later(self, minutes):
        self.clock += timedelta(minutes=minutes)


class SettingsTests(OfficeCase):
    def test_defaults_match_what_was_asked_for(self):
        s = self.office.settings()
        self.assertEqual((s["popular_minutes"], s["all_minutes"]), (5, 30))
        self.assertFalse(s["scanner_enabled"])
        self.assertEqual(s["donate_amount"], 16)

    def test_update_and_validation(self):
        s = self.office.update_settings({"tabs": 6, "donate_url": "https://example.com/give"})
        self.assertEqual(s["tabs"], 6)
        self.assertEqual(s["donate_url"], "https://example.com/give")
        for bad in ({"tabs": 99}, {"tabs": "4"}, {"scope": "moon"}, {"nope": 1},
                    {"donate_url": "javascript:alert(1)"}, {"donate_url": "http://example.com"},
                    {"scanner_enabled": "yes"}):
            with self.assertRaises(ValueError, msg=str(bad)):
                self.office.update_settings(bad)
        self.assertEqual(self.office.settings()["tabs"], 6)


class UsageTests(OfficeCase):
    def test_lookups_people_and_top_cities(self):
        for _ in range(3):
            self.office.record_lookup("DEN", "device-aaaaaaaa")
        self.office.record_lookup("LAS", "device-bbbbbbbb")
        self.office.record_lookup("LAS", None)
        usage = self.office.usage()
        self.assertEqual(usage["today"], {"lookups": 5, "people": 2})
        self.assertEqual(usage["week"]["lookups"], 5)
        self.assertEqual(usage["top_origins"][0], {"origin": "DEN", "lookups": 3})
        self.assertEqual(len(usage["days"]), 14)
        self.assertEqual(usage["days"][-1]["day"], "2026-12-13")

    def test_device_ids_are_not_stored_as_sent(self):
        self.office.record_lookup("DEN", "device-aaaaaaaa")
        rows = self.office._conn().execute("SELECT device FROM device_days").fetchall()
        self.assertNotIn("device-aaaaaaaa", rows[0]["device"])

    def test_prompt_events(self):
        self.assertTrue(self.office.record_event("prompt_shown"))
        self.assertTrue(self.office.record_event("donate_click"))
        self.assertFalse(self.office.record_event("anything_else"))
        self.assertEqual(self.office.usage()["prompt_30d"]["prompt_shown"], 1)


class DonationTests(OfficeCase):
    def test_ledger(self):
        first = self.office.add_donation("16", "Sam", "Venmo", "thanks")
        self.office.add_donation(5.5)
        d = self.office.donations()
        self.assertEqual((d["count"], d["total_cents"]), (2, 2150))
        self.assertTrue(self.office.delete_donation(first["id"]))
        self.assertFalse(self.office.delete_donation(first["id"]))
        self.assertEqual(self.office.donations()["total_cents"], 550)
        for bad in ("abc", 0, -3, 99999999):
            with self.assertRaises(ValueError):
                self.office.add_donation(bad)
        with self.assertRaises(ValueError):
            self.office.add_donation(16, day="12/13/2026")


class ScheduleTests(OfficeCase):
    def setUp(self):
        super().setUp()
        self.office.update_settings({"scanner_enabled": True, "popular_routes": 2})

    def take(self, n=60):
        return self.office.next_batch("test", n)["routes"]

    def finish(self, routes, status="ok", flights=()):
        return self.office.record_results("test", [
            {"origin": r["origin"], "destination": r["destination"], "date": r["date"],
             "status": status, "flights": list(flights)} for r in routes], seconds=30)

    def drain(self):
        """Hand out and finish everything that is due (a scanner takes at most 60 at a time)."""
        done = []
        while True:
            batch = self.take()
            if not batch:
                return done
            self.finish(batch)
            done += batch

    def test_off_means_nothing_is_handed_out(self):
        self.office.update_settings({"scanner_enabled": False})
        self.office.set_markets(MARKETS)
        plan = self.office.next_batch("test", 10)
        self.assertEqual((plan["enabled"], plan["routes"]), (False, []))

    def test_waits_for_the_route_list_unless_told_it_failed(self):
        plan = self.office.next_batch("test", 10)
        self.assertTrue(plan["need_markets"])
        self.assertEqual(plan["routes"], [])
        guessed = self.office.next_batch("test", 10, allow_guess=True)["routes"]
        self.assertEqual(len(guessed), 10)

    def test_route_list_rejects_junk(self):
        with self.assertRaises(ValueError):
            self.office.set_markets([{"fromStation": "DEN", "toStations": ["LAS"]}])

    def test_covers_app_cities_both_days_and_not_others(self):
        self.office.set_markets(MARKETS)
        app_routes = set(self.office.routes("app")[0])
        self.assertIn(("DEN", "XNA"), app_routes)        # DEN is an app city, any destination counts
        self.assertNotIn(("XNA", "DEN"), app_routes)     # XNA is not
        self.assertIn(("XNA", "DEN"), set(self.office.routes("network")[0]))
        self.assertEqual(len(self.take(500)), 60)        # never more than 60 in one go
        self.later(10)                                   # let that hand-out lapse
        searches = [(r["origin"], r["destination"], r["date"]) for r in self.drain()]
        self.assertEqual(len(searches), len(set(searches)))
        self.assertEqual(set(searches), {(o, d, day) for o, d in app_routes
                                         for day in ("2026-12-13", "2026-12-14")})

    def test_popular_cities_only_is_a_smaller_set(self):
        self.office.set_markets(MARKETS + [{"fromStation": "STL", "toStations": ["DEN"]}])
        self.assertIn(("STL", "DEN"), self.office.routes("app")[0])      # in the app, not one of its top 16
        self.assertNotIn(("STL", "DEN"), self.office.routes("top")[0])
        self.assertEqual(self.office.scanner_view()["scope_routes"], {"top": 53, "app": 54, "network": 55})
        self.office.update_settings({"scope": "top"})
        self.assertNotIn(("STL", "DEN"), {(r["origin"], r["destination"]) for r in self.drain()})

    def test_popular_first_but_never_the_whole_batch(self):
        self.office.set_markets(MARKETS)
        popular = self.office.popular()
        self.assertEqual(len(popular), 2)
        batch = self.take(5)
        tiers = [r["tier"] for r in batch]
        self.assertEqual(tiers.count("popular"), 3)      # 60% of 5, most overdue first
        self.assertEqual(tiers.count("all"), 2)
        self.assertEqual(tiers[:3], ["popular"] * 3)
        self.assertTrue(all((r["origin"], r["destination"]) in popular for r in batch[:3]))

    def test_nothing_is_handed_out_twice(self):
        self.office.set_markets(MARKETS)
        first = self.take(10)
        second = self.take(10)
        key = lambda r: (r["origin"], r["destination"], r["date"])
        self.assertFalse({key(r) for r in first} & {key(r) for r in second})

    def test_popular_comes_due_every_5_minutes_and_the_rest_every_30(self):
        self.office.set_markets(MARKETS)
        self.drain()
        self.assertEqual(self.take(), [])
        self.later(6)
        due = self.take()
        self.assertEqual(len(due), 4)                    # 2 popular routes x 2 days
        self.assertEqual({r["tier"] for r in due}, {"popular"})
        self.finish(due)
        self.later(25)
        tiers = [r["tier"] for r in self.drain()]
        self.assertEqual(tiers.count("popular"), 4)
        self.assertEqual(tiers.count("all"), 2 * (len(self.office.routes("app")[0]) - 2))

    def test_results_are_stored_and_sold_out_flights_disappear(self):
        self.office.set_markets(MARKETS)
        route = {"origin": "DEN", "destination": "LAS", "date": "2026-12-14"}
        self.finish([route], flights=[flight("DEN", "LAS", "2026-12-14", "F9 1"),
                                      flight("DEN", "LAS", "2026-12-14", "F9 2")])
        self.assertEqual(len(self.office.cache.get_flights("DEN", "2026-12-14", 60)), 2)
        self.finish([route], flights=[flight("DEN", "LAS", "2026-12-14", "F9 2")])
        left = self.office.cache.get_flights("DEN", "2026-12-14", 60)
        self.assertEqual([f["flight_number"] for f in left], ["F9 2"])
        self.finish([route], flights=[])
        self.assertEqual(self.office.cache.get_flights("DEN", "2026-12-14", 60), [])
        self.assertFalse(self.office.cache.is_stale("DEN", "2026-12-14", 60))

    def test_block_pauses_longer_each_time_and_skipped_work_goes_back(self):
        self.office.set_markets(MARKETS)
        batch = self.take(4)
        out = self.office.record_results("test", [
            {**batch[0], "status": "ok", "flights": []},
            {**batch[1], "status": "blocked"},
            {**batch[2], "status": "skipped"},
            {**batch[3], "status": "skipped"},
        ], seconds=20)
        self.assertEqual((out["ok"], out["blocked"], out["skipped"]), (1, 1, 2))
        pause = self.office.pause_state()
        self.assertTrue(pause["paused"])
        self.assertEqual(pause["kind"], "blocked")
        self.assertEqual(parse_iso(pause["until"]), self.clock + timedelta(minutes=10))
        plan = self.office.next_batch("test", 10)
        self.assertEqual(plan["routes"], [])
        self.assertIn("paused_until", plan)

        self.later(11)
        again = self.take(4)
        skipped = {(batch[i]["origin"], batch[i]["destination"], batch[i]["date"]) for i in (2, 3)}
        self.assertTrue(skipped <= {(r["origin"], r["destination"], r["date"]) for r in again})
        self.finish(again[:1], status="blocked")
        self.assertEqual(parse_iso(self.office.pause_state()["until"]), self.clock + timedelta(minutes=20))

        self.office.resume()
        self.assertFalse(self.office.pause_state()["paused"])
        self.finish(self.take(2))                         # a clean round clears the streak
        self.assertEqual(self.office.pause_state()["streak"], 0)

    def test_failed_searches_only_pause_once_they_keep_failing(self):
        self.office.set_markets(MARKETS)
        for _ in range(2):
            self.finish(self.take(2), status="error")
            self.assertFalse(self.office.pause_state()["paused"])
        self.finish(self.take(2), status="error")
        pause = self.office.pause_state()
        self.assertEqual((pause["paused"], pause["kind"]), (True, "errors"))

    def test_scanner_view_adds_up(self):
        self.office.set_markets(MARKETS)
        batch = self.take(6)
        self.finish(batch, flights=[flight("DEN", "LAS", "2026-12-13")])
        view = self.office.scanner_view()
        tiers = view["tiers"]
        total = tiers["popular"]["searches"] + tiers["all"]["searches"]
        self.assertEqual(total, 2 * len(self.office.routes("app")[0]))
        self.assertEqual(tiers["popular"]["on_time"] + tiers["all"]["on_time"], 6)
        self.assertEqual(view["hour"]["searches"], 6)
        self.assertAlmostEqual(view["per_minute"], 12.0)   # 6 searches in 30 seconds
        self.assertGreater(view["sweep_minutes"], 0)
        self.assertEqual(sum(c["searches"] for c in view["cities"]), total)
        self.assertEqual(view["flights_shown"]["today"], 1)

    def test_older_scanners_still_count(self):
        self.office.set_markets(MARKETS)
        self.office.record_legacy_submit(
            "github-actions-g0", [flight("DEN", "LAS", "2026-12-14")],
            [{"origin": "DEN", "destination": "LAS", "date": "2026-12-14"},
             {"origin": "DEN", "destination": "LAX", "date": "2026-12-14"}])
        view = self.office.scanner_view()
        self.assertEqual(view["hour"]["searches"], 2)
        self.assertEqual(view["batches"][0]["worker"], "github-actions-g0")


class AuthTests(unittest.TestCase):
    def setUp(self):
        config.update(admin_hash=None)
        config.SETUP_CODE_PATH.unlink(missing_ok=True)
        self.auth = AdminAuth()

    def test_first_password_needs_the_setup_code(self):
        self.assertFalse(self.auth.configured())
        code = self.auth.setup_code()
        self.assertEqual(code, config.SETUP_CODE_PATH.read_text("utf-8").split()[0])
        self.assertEqual(self.auth.setup_code(), code)        # stable until used
        with self.assertRaises(AuthError):
            self.auth.create_password("WRNG-CODE", "long enough password")
        with self.assertRaises(AuthError):
            self.auth.create_password(code, "short")
        self.auth.create_password(code.lower().replace("-", " "), "long enough password")
        self.assertTrue(self.auth.configured())
        self.assertFalse(config.SETUP_CODE_PATH.exists())
        self.assertIsNone(self.auth.setup_code())
        with self.assertRaises(AuthError):
            self.auth.create_password(code, "another long password")
        self.assertNotIn("long enough password", config.CONFIG_PATH.read_text("utf-8"))

    def test_sessions(self):
        self.auth.create_password(self.auth.setup_code(), "long enough password")
        self.assertTrue(self.auth.check_password("long enough password"))
        self.assertFalse(self.auth.check_password("long enough passwore"))
        token = self.auth.make_token()
        self.assertTrue(self.auth.check_token(token))
        self.assertFalse(self.auth.check_token(token[:-1] + ("0" if token[-1] != "0" else "1")))
        expired = "1." + token.split(".", 1)[1]
        self.assertFalse(self.auth.check_token(expired))
        self.assertFalse(self.auth.check_token(""))
        other = self.auth.make_token()
        self.auth.sign_out(token)
        self.assertFalse(self.auth.check_token(token))
        self.assertTrue(self.auth.check_token(other))
        self.auth.change_password("long enough password", "a different password")
        self.assertFalse(self.auth.check_token(other))       # changing it signs everyone out
        with self.assertRaises(AuthError):
            self.auth.change_password("wrong", "whatever it is!!")

    def test_rate_limiter(self):
        limiter = RateLimiter()
        self.assertTrue(all(limiter.allow("k", 3, 60) for _ in range(3)))
        self.assertFalse(limiter.allow("k", 3, 60))
        self.assertTrue(limiter.allow("other", 3, 60))


class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from fastapi.testclient import TestClient
        import server
        cls.server = server
        config.update(admin_hash=None)
        config.SETUP_CODE_PATH.unlink(missing_ok=True)
        cls.client = TestClient(server.app)
        cls.worker = {"X-Worker-Key": config.worker_key()}
        cls.admin = {"X-GW-Admin": "1"}

    def test_1_back_office_is_closed_until_a_password_is_set(self):
        c = self.client
        self.assertEqual(c.get("/api/admin/session").json(),
                         {"setup_needed": True, "signed_in": False, "min_password": 10})
        self.assertEqual(c.get("/api/admin/state").status_code, 401)
        self.assertEqual(c.post("/api/admin/settings", json={"tabs": 2}, headers=self.admin).status_code, 401)
        bad = c.post("/api/admin/setup", json={"code": "NOPE-NOPE", "password": "a long password"}, headers=self.admin)
        self.assertEqual(bad.status_code, 400)
        code = config.SETUP_CODE_PATH.read_text("utf-8").split()[0]
        ok = c.post("/api/admin/setup", json={"code": code, "password": "a long password"}, headers=self.admin)
        self.assertEqual(ok.status_code, 200)
        self.assertIn("httponly", ok.headers["set-cookie"].lower())
        self.assertIn("samesite=strict", ok.headers["set-cookie"].lower())
        self.assertTrue(c.get("/api/admin/session").json()["signed_in"])

    def test_2_state_settings_and_donations(self):
        c = self.client
        state = c.get("/api/admin/state").json()
        self.assertEqual(set(state), {"usage", "donations", "scanner", "settings", "activity", "server"})
        self.assertEqual(c.post("/api/admin/settings", json={"tabs": 2}).status_code, 400)   # no header
        self.assertEqual(c.post("/api/admin/settings", json={"tabs": 99}, headers=self.admin).status_code, 400)
        saved = c.post("/api/admin/settings", json={"donate_url": "https://example.com/give"}, headers=self.admin)
        self.assertEqual(saved.json()["settings"]["donate_url"], "https://example.com/give")
        self.assertEqual(c.get("/api/config").json(),
                         {"donate_url": "https://example.com/give", "donate_amount": 16, "donate_prompt": True})
        added = c.post("/api/admin/donations", json={"amount": "16", "name": "=Sam", "method": "Venmo"}, headers=self.admin)
        self.assertEqual(added.status_code, 200)
        csv_text = c.get("/api/admin/export.csv?what=donations").text
        self.assertIn("16.00,'=Sam,Venmo", csv_text)
        self.assertEqual(c.post(f"/api/admin/donations/{added.json()['id']}/delete", headers=self.admin).status_code, 200)
        self.assertEqual(c.post("/api/admin/donations", json={"amount": "x"}, headers=self.admin).status_code, 400)

    def test_3_lookups_are_counted_but_background_refreshes_are_not(self):
        c = self.client
        before = c.get("/api/admin/state").json()["usage"]["today"]["lookups"]
        device = {"X-GW-Device": "0123456789abcdef"}
        self.assertEqual(c.get("/api/scan-all?origin=den", headers=device).status_code, 200)
        self.assertEqual(c.get("/api/scan-all?origin=DEN&auto=1", headers=device).status_code, 200)
        usage = c.get("/api/admin/state").json()["usage"]
        self.assertEqual(usage["today"]["lookups"], before + 1)
        self.assertEqual(usage["today"]["people"], 1)
        self.assertEqual(c.post("/api/event", json={"kind": "prompt_shown"}).status_code, 204)
        self.assertEqual(c.get("/api/scan-all?origin=D3N", headers=device).status_code, 422)
        self.assertEqual(c.get("/api/scan-all?origin=XNA", headers=device).status_code, 200)   # not an app city
        self.assertEqual(c.get("/api/admin/state").json()["usage"]["today"]["lookups"], before + 1)
        self.assertEqual(c.get("/api/scan-all?origin=DEN&date=2020-01-01").status_code, 400)
        yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        self.assertEqual(c.get(f"/api/scan-all?origin=DEN&date={yesterday}&auto=1").status_code, 200)

    def test_4_scanner_round_trip(self):
        c = self.client
        self.assertEqual(c.post("/api/worker/next", json={"worker_id": "t"}).status_code, 401)
        off = c.post("/api/worker/next", json={"worker_id": "t", "capacity": 4}, headers=self.worker).json()
        self.assertFalse(off["enabled"])
        c.post("/api/admin/settings", json={"scanner_enabled": True}, headers=self.admin)
        waiting = c.post("/api/worker/next", json={"worker_id": "t", "capacity": 4}, headers=self.worker).json()
        self.assertTrue(waiting["need_markets"])
        self.assertEqual(waiting["routes"], [])
        self.assertEqual(c.post("/api/worker/markets", json={"markets": MARKETS}, headers=self.worker).status_code, 200)
        plan = c.post("/api/worker/next", json={"worker_id": "t", "capacity": 4}, headers=self.worker).json()
        self.assertEqual(len(plan["routes"]), 4)
        first = plan["routes"][0]
        results = [{**r, "status": "ok", "flights": []} for r in plan["routes"]]
        results[0]["flights"] = [flight(first["origin"], first["destination"], first["date"])]
        report = c.post("/api/worker/report", json={"worker_id": "t", "results": results, "seconds": 24},
                        headers=self.worker).json()
        self.assertEqual((report["ok"], report["stored"]), (4, 1))
        shown = c.get(f"/api/scan-all?origin={first['origin']}&date={first['date']}&auto=1").json()
        self.assertEqual(shown["count"], 1)
        self.assertTrue(shown["fresh"])
        self.assertGreaterEqual(shown["checked"]["routes"], 1)
        view = c.get("/api/admin/state").json()["scanner"]
        self.assertEqual(view["hour"]["ok"], 4)
        self.assertEqual(view["worker"]["id"], "t")

    def test_5_older_scanner_api_still_works(self):
        c = self.client
        tomorrow = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
        sent = c.post("/api/worker/submit", headers=self.worker, json={
            "worker_id": "github-actions-g0", "flights": [flight("ATL", "MCO", tomorrow)],
            "scanned_routes": [{"origin": "ATL", "destination": "MCO", "date": tomorrow}]})
        self.assertEqual(sent.json()["stored"], 1)
        self.assertEqual(c.get(f"/api/flights?origin=ATL&date={tomorrow}&auto=1").json()["count"], 1)
        self.assertEqual(c.get("/api/worker/assignments?worker_id=pi-1", headers=self.worker).status_code, 200)
        self.assertEqual(c.get("/api/worker/status", headers=self.worker).status_code, 200)
        self.assertEqual(c.get("/api/worker/status").status_code, 401)

    def test_6_pages_and_sign_out(self):
        c = self.client
        admin = c.get("/admin")
        self.assertEqual(admin.status_code, 200)
        self.assertIn("script-src 'self'", admin.headers["content-security-policy"])
        self.assertEqual(c.get("/").status_code, 200)
        self.assertEqual(c.get("/landing").status_code, 200)
        self.assertEqual(c.get("/health").json()["status"], "ok")
        wrong = c.post("/api/admin/login", json={"password": "not the password"}, headers=self.admin)
        self.assertEqual(wrong.status_code, 401)
        c.post("/api/admin/logout", headers=self.admin)
        self.assertEqual(c.get("/api/admin/state").status_code, 401)
        back = c.post("/api/admin/login", json={"password": "a long password"}, headers=self.admin)
        self.assertEqual(back.status_code, 200)
        self.assertEqual(c.get("/api/admin/state").status_code, 200)


# ── the scanner, with a fake browser page ───────────────────────────────────

def flight_data(*gowild_fares, origin="DEN", dest="LAS", date="2026-12-14"):
    flights = [{
        "isGoWildFareEnabled": fare > 0, "goWildFare": fare, "duration": "1 hr 55 min",
        "stopCount": 0, "stopsText": "Nonstop", "standardFare": 120.0, "economyFare": 80.0,
        "legs": [{"flightNumber": 1000 + i, "carrierCode": "F9",
                  "departureDateFormatted": "6:00 AM", "arrivalDateFormatted": "7:55 AM"}],
    } for i, fare in enumerate(gowild_fares)]
    data = {"journeys": [{"departureStation": origin, "arrivalStation": dest,
                          "departureDate": f"{date}T00:00:00", "flights": flights}]}
    return json.dumps(data).replace('"', "&quot;")


class FakePage:
    """Stands in for a browser tab: it answers the calls the scanner makes."""

    def __init__(self, form="REDIRECTING", lands_on="https://booking.flyfrontier.com/Flight/Select",
                 data=None, explode=False):
        self.url = "about:blank"
        self.form, self.lands_on, self.data, self.explode = form, lands_on, data, explode
        self.closed = False

    async def goto(self, url, **_):
        self.url = url

    async def wait_for_timeout(self, _ms):
        await asyncio.sleep(0)

    async def evaluate(self, script, _arg=None):
        if self.explode:
            raise RuntimeError("tab crashed")
        if "getElementById" in script:
            return self.form
        return self.data or ""

    async def wait_for_url(self, _pattern, timeout=0):
        self.url = self.lands_on
        if "Flight/Select" not in self.url:
            raise TimeoutError("did not reach the results page")

    async def wait_for_function(self, _script, timeout=0):
        if not self.data:
            raise TimeoutError("no data")

    async def close(self):
        self.closed = True


class ScanRouteTests(unittest.TestCase):
    def scan(self, page):
        return asyncio.run(actions_scanner.scan_route_detailed(page, "DEN", "LAS", "2026-12-14"))

    def test_finds_gowild_flights_and_counts_all_listed(self):
        status, flights, listed = self.scan(FakePage(data=flight_data(15.41, -1, 15.41)))
        self.assertEqual((status, len(flights), listed), ("ok", 2, 3))
        self.assertEqual(flights[0]["origin"], "DEN")
        self.assertEqual(flights[0]["date"], "2026-12-14")
        self.assertEqual(flights[0]["gowild_fare"], 15.41)

    def test_route_with_no_gowild_seats_is_still_ok(self):
        self.assertEqual(self.scan(FakePage(data=flight_data(-1)))[:2], ("ok", []))

    def test_statuses_when_it_does_not_work(self):
        blocked = FakePage(lands_on="https://booking.flyfrontier.com/Flight/Redirect")
        self.assertEqual(self.scan(blocked), ("blocked", [], 0))
        self.assertIn("www.flyfrontier.com", blocked.url)      # went back to the home page
        self.assertEqual(self.scan(FakePage(form="NO_FORM")), ("noform", [], 0))
        self.assertEqual(self.scan(FakePage(data=None)), ("nodata", [], 0))
        self.assertEqual(self.scan(FakePage(lands_on="https://www.flyfrontier.com/oops")), ("error", [], 0))
        self.assertEqual(self.scan(FakePage(explode=True)), ("error", [], 0))

    def test_old_entry_point_still_returns_just_the_flights(self):
        page = FakePage(data=flight_data(15.41))
        flights = asyncio.run(actions_scanner.scan_route(page, "DEN", "LAS", "2026-12-14"))
        self.assertEqual(len(flights), 1)


class LocalScannerTests(unittest.TestCase):
    def run_batch(self, pages, routes):
        scanner = local_scanner.Scanner()
        scanner.browser = scanner.ctx = scanner.pw = object()   # pretend a browser is open
        scanner.tabs = [{"page": p, "searches": 0} for p in pages]
        return asyncio.run(scanner.run(routes, len(pages)))

    def routes(self, n):
        return [{"origin": "DEN", "destination": d, "date": "2026-12-14", "tier": "all"}
                for d in ["LAS", "LAX", "MCO", "ATL", "PHX", "MIA"][:n]]

    def test_every_search_gets_a_result(self):
        results = self.run_batch([FakePage(data=flight_data(15.41)), FakePage(data=flight_data(-1))], self.routes(6))
        self.assertEqual(len(results), 6)
        self.assertEqual({r["status"] for r in results}, {"ok"})
        self.assertEqual({r["destination"] for r in results}, {"LAS", "LAX", "MCO", "ATL", "PHX", "MIA"})

    def test_a_block_stops_every_tab_and_hands_the_rest_back(self):
        blocked = FakePage(lands_on="https://booking.flyfrontier.com/Flight/Redirect")
        results = self.run_batch([blocked], self.routes(5))
        statuses = [r["status"] for r in results]
        self.assertEqual(statuses, ["blocked", "skipped", "skipped", "skipped", "skipped"])
        self.assertNotIn("flights", results[1])


if __name__ == "__main__":
    unittest.main(verbosity=2)
