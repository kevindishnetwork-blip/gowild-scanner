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
for _name in ("GOWILD_DB_PATH", "GOWILD_ADMIN_PASSWORD", "GOWILD_WORKER_KEY", "GOWILD_CACHE_TTL",
              "GOWILD_PRIVATE", "GOWILD_PRIVATE_LOGINS", "GOWILD_MIN_PASSWORD", "GOWILD_SERVER",
              "GOWILD_MIRROR", "GOWILD_MIRROR_KEY_SHA256", "GOWILD_MIRROR_EVERY"):
    os.environ.pop(_name, None)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402
import actions_scanner  # noqa: E402
import local_scanner  # noqa: E402
from backoffice import (AdminAuth, AuthError, BackOffice, DIRECT_DAYS, RateLimiter, flight_legs, iso,  # noqa: E402
                        parse_iso)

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
        # These are about the order of the work, so the speed limit is off here.
        self.office.update_settings({"scanner_enabled": True, "popular_routes": 2, "searches_per_hour": 0,
                                     "direct_only": False})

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

    def test_a_city_someone_looked_up_goes_ahead_of_the_background(self):
        self.office.set_markets(MARKETS)
        self.office.update_settings({"popular_routes": 0})
        self.office.record_lookup("LAS")
        self.assertEqual(set(self.office.looking_at()), {"LAS"})
        batch = self.take(4)                             # LAS has 2 routes x 2 days
        self.assertEqual({(r["tier"], r["origin"]) for r in batch}, {("wanted", "LAS")})
        self.assertEqual({r["tier"] for r in self.take(3)}, {"all"})

    def test_popular_still_goes_first_when_a_city_is_being_looked_at(self):
        self.office.set_markets(MARKETS)
        popular = self.office.popular()
        city = next(c for c in ("LAS", "LAX", "DEN") if all(origin != c for origin, _ in popular))
        self.office.record_lookup(city)
        batch = self.take(5)
        self.assertEqual([r["tier"] for r in batch], ["popular"] * 3 + ["wanted"] * 2)   # 60% of 5, then the city
        self.assertEqual({r["origin"] for r in batch[3:]}, {city})

    def test_looked_up_cities_come_due_every_30_minutes_for_an_hour(self):
        self.office.set_markets(MARKETS)
        self.office.update_settings({"popular_routes": 0})
        self.drain()
        self.office.record_lookup("LAS")
        self.assertEqual(self.take(), [])                # checked a moment ago
        self.later(31)
        batch = self.take(4)
        self.assertEqual({(r["tier"], r["origin"]) for r in batch}, {("wanted", "LAS")})
        self.finish(batch)
        self.later(31)                                   # 62 minutes since anyone looked
        self.assertEqual(self.office.looking_at(), {})
        self.assertEqual({r["tier"] for r in self.drain()}, {"all"})

    def test_app_is_told_when_its_city_is_being_rechecked(self):
        self.office.set_markets(MARKETS)
        self.assertFalse(self.office.rechecking("LAS"))  # nobody has looked it up
        self.office.record_lookup("LAS")
        self.assertFalse(self.office.rechecking("LAS"))  # no scanner has been heard from
        self.take(1)
        self.assertTrue(self.office.rechecking("LAS"))
        self.assertFalse(self.office.rechecking("DEN"))
        self.later(5)                                    # the scanner has gone quiet
        self.assertFalse(self.office.rechecking("LAS"))
        self.take(1)
        self.assertTrue(self.office.rechecking("LAS"))
        self.office.update_settings({"scanner_enabled": False})
        self.assertFalse(self.office.rechecking("LAS"))

    def test_scanner_view_shows_which_cities_are_being_looked_at(self):
        self.office.set_markets(MARKETS)
        self.office.update_settings({"popular_routes": 0})
        self.office.record_lookup("LAS")
        self.later(10)
        view = self.office.scanner_view()
        self.assertEqual(view["looking"], [{"origin": "LAS", "minutes_ago": 10.0}])
        tiers = view["tiers"]
        self.assertEqual(tiers["wanted"]["searches"], 4)
        self.assertEqual(tiers["wanted"]["target_minutes"], 60)      # "every 30 to 60 minutes"
        self.assertEqual(sum(t["searches"] for t in tiers.values()), 2 * len(self.office.routes("app")[0]))
        self.assertEqual([c["origin"] for c in view["cities"] if c["looking"]], ["LAS"])
        self.assertAlmostEqual(view["needed_per_minute"], 4 / 60)    # nothing popular, one small city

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
        total = sum(t["searches"] for t in tiers.values())
        self.assertEqual(total, 2 * len(self.office.routes("app")[0]))
        self.assertEqual(sum(t["on_time"] for t in tiers.values()), 6)
        self.assertEqual(tiers["wanted"]["searches"], 0)             # nobody has looked anything up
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


class SpeedLimitTests(OfficeCase):
    """The speed limit: so many searches an hour, one at a time, evenly spaced."""

    def setUp(self):
        super().setUp()
        self.office.update_settings({"scanner_enabled": True, "popular_routes": 2, "direct_only": False})
        self.office.set_markets(MARKETS)

    def ask(self, n=24):
        return self.office.next_batch("test", n)

    def finish(self, routes, status="ok"):
        return self.office.record_results("test", [
            {"origin": r["origin"], "destination": r["destination"], "date": r["date"],
             "status": status, "flights": []} for r in routes], seconds=20)

    def test_a_new_install_starts_slow(self):
        self.assertEqual(self.office.settings()["searches_per_hour"], 8)

    def test_one_search_at_a_time_with_the_same_gap_between(self):
        first = self.ask()
        self.assertEqual(len(first["routes"]), 1)
        self.assertEqual(first["tabs"], 1)               # one page on Frontier's site, not four
        self.finish(first["routes"])
        again = self.ask()
        self.assertEqual(again["routes"], [])
        self.assertTrue(again["limited"])
        self.assertTrue(5 <= again["wait"] <= 60)
        self.later(7)                                    # 8 an hour is one every 7.5 minutes
        self.assertEqual(self.ask()["routes"], [])
        self.later(0.5)
        self.assertEqual(len(self.ask()["routes"]), 1)

    def test_an_hour_of_asking_gets_exactly_the_limit(self):
        for limit in (5, 8, 10):
            self.office.update_settings({"searches_per_hour": limit})
            self.office._meta_set("limit_last", None)
            handed = 0
            for _ in range(120):                         # a scanner asking every 30 seconds
                batch = self.ask()["routes"]
                handed += len(batch)
                self.finish(batch)
                self.later(0.5)
            self.assertEqual(handed, limit, limit)

    def day_of_searches(self, count, minutes=2):
        """The scanner works through `count` searches, one every few minutes. Each route turns
        out to have a nonstop leaving much later. Returns what was searched, in order."""
        self.office.update_settings({"searches_per_hour": int(60 / minutes)})
        self.office._utc_offset = -360                   # home's clock; the test starts at noon
        done = []
        for _ in range(count):
            self.later(minutes)
            (r,) = self.ask()["routes"]
            done.append((r["origin"], r["destination"], r["date"]))
            self.office.record_results("test", [{
                "origin": r["origin"], "destination": r["destination"], "date": r["date"], "status": "ok", "flights": [],
                "direct": [{"date": r["date"], "flight_number": "F9 1", "departure_utc": "2026-12-15T09:00:00Z"}]}], seconds=9)
        return done

    def test_with_a_limit_every_route_gets_its_turn(self):
        routes = set(self.office.routes("app")[0])
        done = self.day_of_searches(2 * len(routes))
        self.assertEqual({(o, d) for o, d, _ in done}, routes)        # nobody waits for ever
        self.assertEqual(len(set(done)), len(done))                   # and nobody goes twice before all have gone

    def test_every_city_gets_a_first_look_before_any_gets_a_second(self):
        self.later(6 * 60)                               # evening, so all of it goes to tomorrow
        cities = {origin for origin, _ in self.office.routes("app")[0]}
        self.assertEqual({origin for origin, _, _ in self.day_of_searches(len(cities))}, cities)

    def test_with_a_limit_popular_routes_come_round_more_often(self):
        popular, routes = set(self.office.popular()), set(self.office.routes("app")[0])
        done = [(o, d) for o, d, _ in self.day_of_searches(8 * len(routes))[2 * len(routes):]]
        each = lambda group: sum(done.count(r) for r in group) / len(group)
        self.assertGreater(each(popular), 1.8 * each(routes - popular))
        self.assertGreater(min(done.count(r) for r in routes), 0)

    def test_with_a_limit_a_city_being_looked_at_goes_first(self):
        popular = self.office.popular()
        city = next(c for c in ("LAS", "LAX", "DEN") if all(origin != c for origin, _ in popular))
        self.office.record_lookup(city, "a" * 16)
        first, second = self.day_of_searches(2)          # both days, before any other city
        self.assertEqual((first[0], second[0], {first[2], second[2]}), (city, city, {self.office.day(0), self.office.day(1)}))

    def test_a_city_being_looked_at_with_no_known_route_gets_every_other_search(self):
        self.office.update_settings({"direct_only": True, "searches_per_hour": 30})
        known = [("DEN", "LAS"), ("DEN", "LAX"), ("LAX", "DEN")]
        self.office.record_results("test", [{"origin": a, "destination": b, "date": self.office.day(1), "status": "ok",
                                             "flights": [], "nonstop": 1, "legs": [[a, b]]} for a, b in known], seconds=5)
        self.office.record_lookup("MCO", "a" * 16)
        tiers = []
        for _ in range(6):
            self.later(2)
            (r,) = self.ask()["routes"]
            tiers.append((r["tier"], r["origin"]))
            self.finish([r])
        self.assertEqual(sum(1 for t in tiers if t == ("learn", "MCO")), 3, tiers)

    def test_in_the_evening_tomorrow_goes_first(self):
        self.later(6 * 60)                               # six in the evening at home
        done = self.day_of_searches(20)
        self.assertEqual({date for _, _, date in done}, {self.office.day(1)})

    def test_nothing_is_spent_on_a_day_with_no_more_nonstops(self):
        self.office.update_settings({"searches_per_hour": 60})
        today, gone, still = self.office.day(0), ("DEN", "LAS"), ("DEN", "LAX")
        search = lambda route, leaves: self.office.record_results("test", [{
            "origin": route[0], "destination": route[1], "date": today, "status": "ok", "flights": [], "direct": [
                {"date": today, "flight_number": "F9 1", "departure_utc": at} for at in leaves]}], seconds=9)
        search(gone, ["2026-12-13T17:00:00Z"])           # left an hour ago
        search(still, ["2026-12-13T17:00:00Z", "2026-12-14T05:00:00Z"])
        search(("DEN", "MCO"), [])                       # flies nonstop, but not today
        later = {(o, d) for o, d, date in self.day_of_searches(260) if date == today}
        self.assertIn(still, later)
        self.assertFalse(later & {gone, ("DEN", "MCO")})

    def test_no_limit_gives_the_full_batch_again(self):
        self.office.update_settings({"searches_per_hour": 0})
        batch = self.ask(6)
        self.assertEqual(len(batch["routes"]), 6)
        self.assertEqual(batch["tabs"], 4)
        self.assertNotIn("limited", batch)

    def test_the_pause_still_comes_first(self):
        for _ in range(3):                               # three failed searches in a row
            batch = self.ask()["routes"]
            self.finish(batch, status="error")
            self.later(8)
        paused = self.ask()
        self.assertEqual(paused["routes"], [])
        self.assertIn("paused_until", paused)

    def test_the_back_office_shows_the_limit_and_the_day_hour_by_hour(self):
        for _ in range(3):
            batch = self.ask()["routes"]
            self.finish(batch)
            self.later(40)                               # spills into the next hours
        view = self.office.scanner_view()
        self.assertAlmostEqual(view["limit_per_minute"], 8 / 60)
        self.assertLessEqual(view["per_minute"], 8 / 60 + 1e-9)
        self.assertEqual([h["hour"] for h in view["hours"]], ["2026-12-13T19", "2026-12-13T18"])
        self.assertEqual([(h["searches"], h["ok"], h["errors"]) for h in view["hours"]], [(1, 1, 0), (2, 2, 0)])
        self.office.update_settings({"searches_per_hour": 0})
        self.assertIsNone(self.office.scanner_view()["limit_per_minute"])


class DirectRoutesTests(OfficeCase):
    """Nonstop routes only: the scanner finds out which routes fly nonstop and searches those."""

    NEXT = "2026-12-14"

    def setUp(self):
        super().setUp()
        self.office.update_settings({"scanner_enabled": True, "popular_routes": 2, "searches_per_hour": 0})
        self.office.set_markets(MARKETS)
        self.routes = self.office.routes("app")[0]

    def report(self, origin, dest, nonstop=None, legs=None, flights=(), status="ok", date=None):
        result = {"origin": origin, "destination": dest, "date": date or self.NEXT, "status": status,
                  "flights": list(flights)}
        if nonstop is not None:
            result["nonstop"] = nonstop
        if legs is not None:
            result["legs"] = legs
        return self.office.record_results("test", [result], seconds=5)

    def row(self, origin, dest):
        found = self.office._conn().execute(
            "SELECT seen_at, looked_at, misses FROM direct_routes WHERE origin = ? AND destination = ?",
            (origin, dest)).fetchone()
        return None if found is None else dict(found)

    def covered(self):
        return self.office.covered(self.office.settings())

    def to_learn(self, looking=()):
        return self.office._to_learn(self.office.settings(), self.office.now(), dict.fromkeys(looking, "x"))

    def ask(self, n=1):
        return self.office.next_batch("test", n)["routes"]

    def test_it_is_on_to_start_and_nothing_is_known_yet(self):
        self.assertTrue(self.office.settings()["direct_only"])
        self.assertEqual(self.covered(), [])
        self.assertEqual(self.office.popular(), [])
        view = self.office.scanner_view()["direct"]
        self.assertEqual((view["on"], view["known"], view["none"]), (True, 0, 0))
        self.assertEqual(view["unknown"], len(self.routes))
        self.assertEqual(view["routes"], len(self.routes))

    def test_a_nonstop_listed_for_the_route_makes_it_one(self):
        self.report("DEN", "LAS", nonstop=2)
        self.assertEqual(self.office.direct_pairs(), {("DEN", "LAS")})
        self.assertEqual(self.covered(), [("DEN", "LAS")])
        self.assertEqual(self.row("DEN", "LAS"), {"seen_at": iso(self.clock), "looked_at": iso(self.clock), "misses": 0})

    def test_a_one_stop_trip_is_two_nonstop_flights(self):
        self.report("DEN", "MCO", nonstop=0, legs=[["DEN", "LAS"], ["LAS", "MCO"], ["den", "lax"], ["DEN", "DEN"], "junk"])
        self.assertEqual(self.office.direct_pairs(), {("DEN", "LAS"), ("LAS", "MCO"), ("DEN", "LAX")})
        self.assertEqual(set(self.covered()), {("DEN", "LAS"), ("DEN", "LAX")})   # LAS to MCO is not on the route list
        self.assertEqual(self.row("DEN", "MCO"), {"seen_at": None, "looked_at": iso(self.clock), "misses": 1})
        self.assertIsNone(self.row("DEN", "LAS")["looked_at"])                # seen, but not searched itself

    def test_the_gowild_flights_found_teach_it_too(self):
        """An older scanner does not say what it saw; the flights it found still do."""
        via = {**flight("DEN", "MCO", self.NEXT, "F9 7"), "gowild_fare": 25.21, "stops": 1, "stops_text": "1 Stop LAS"}
        self.report("DEN", "MCO", flights=[via])
        self.report("DEN", "LAX", flights=[flight("DEN", "LAX", self.NEXT)])
        self.report("LAX", "DEN")
        self.assertEqual(self.office.direct_pairs(), {("DEN", "LAS"), ("LAS", "MCO"), ("DEN", "LAX")})
        self.assertEqual((self.row("DEN", "MCO")["misses"], self.row("LAX", "DEN")["misses"]), (1, 1))
        self.assertEqual(self.row("DEN", "LAX")["misses"], 0)

    def test_a_flight_record_is_read_only_when_it_is_plain(self):
        legs = lambda stops, text: flight_legs("DEN", "MCO", {"stops": stops, "stops_text": text})
        self.assertEqual(legs(0, "Nonstop"), [("DEN", "MCO")])
        self.assertEqual(legs(0, ""), [("DEN", "MCO")])
        self.assertEqual(legs(1, "1 Stop PHX"), [("DEN", "PHX"), ("PHX", "MCO")])
        self.assertEqual(legs(1, "1 stop phx"), [("DEN", "PHX"), ("PHX", "MCO")])
        self.assertEqual(legs(2, "2 Stops"), [])
        self.assertEqual(legs(1, "Nonstop"), [])             # says both: believe neither
        self.assertEqual(legs(0, "1 Stop PHX"), [])
        self.assertEqual(legs(1, "1 Stop"), [])

    def test_only_nonstop_routes_are_kept_fresh_and_the_rest_get_one_look(self):
        self.report("DEN", "LAS", nonstop=1)
        batch = self.ask(60)
        kept = [r for r in batch if r["tier"] != "learn"]
        looks = [r for r in batch if r["tier"] == "learn"]
        self.assertEqual({(r["origin"], r["destination"]) for r in kept}, {("DEN", "LAS")})
        self.assertEqual(len(kept), 1)                        # today; tomorrow was the search just reported
        self.assertEqual({r["date"] for r in looks}, {self.NEXT})
        self.assertNotIn(("DEN", "LAS"), {(r["origin"], r["destination"]) for r in looks})
        self.assertEqual(len(looks), min(59, len(self.routes) - 1))
        self.assertEqual(len({(r["origin"], r["destination"]) for r in looks}), len(looks))

    def test_under_the_speed_limit_one_search_in_four_finds_out(self):
        self.office.update_settings({"searches_per_hour": 8})
        self.report("DEN", "LAS", nonstop=1)
        self.report("LAX", "DEN", nonstop=1)
        tiers = []
        for _ in range(8):
            self.later(8)
            (route,) = self.ask(24)
            tiers.append(route["tier"])
            self.report(route["origin"], route["destination"], nonstop=int(route["tier"] != "learn"), date=route["date"])
        self.assertEqual(tiers, ["popular", "popular", "popular", "learn"] * 2)
        self.assertEqual(self.office.scanner_view()["direct"]["none"], 2)

    def test_at_full_speed_a_quarter_of_each_round_finds_out(self):
        for dest in ("DEN", "LAS", "LAX", "ATL", "PHX", "MIA", "DFW", "ORD", "IAH", "SFO", "SEA", "EWR"):
            self.report("MCO", dest, nonstop=1, date="2026-12-01")     # a day no longer searched
        tiers = [r["tier"] for r in self.ask(12)]
        self.assertEqual(tiers.count("learn"), 3)
        self.assertEqual(tiers.count("popular"), 4)                    # two popular routes, both days
        self.assertEqual(tiers.count("all"), 5)
        tiers = [r["tier"] for r in self.ask(12)]                      # nothing popular left to do
        self.assertEqual((tiers.count("learn"), tiers.count("all")), (3, 9))

    def test_finding_out_starts_with_the_city_someone_is_looking_at_then_the_biggest_routes(self):
        score = self.office._scorer()
        order = self.to_learn()
        self.assertEqual(sorted(order), sorted(self.routes))
        self.assertEqual(order, sorted(order, key=lambda r: (-score(r), r)))
        self.assertEqual({origin for origin, _ in self.to_learn(looking=["LAS"])[:2]}, {"LAS"})
        self.office.record_lookup("LAS")
        (first,) = self.ask(1)
        self.assertEqual((first["tier"], first["origin"], first["date"]), ("learn", "LAS", self.NEXT))

    def test_a_route_with_no_nonstop_gets_another_look_later_and_later_each_time(self):
        self.report("DEN", "MCO", nonstop=0)
        self.assertNotIn(("DEN", "MCO"), self.to_learn())
        self.later(3 * 1440 - 60)
        self.assertNotIn(("DEN", "MCO"), self.to_learn())
        self.later(61)
        self.assertEqual(self.to_learn()[-1], ("DEN", "MCO"))          # after every route never looked at
        self.report("DEN", "MCO", nonstop=0)
        self.later(5 * 1440)
        self.assertNotIn(("DEN", "MCO"), self.to_learn())              # second time: six days
        self.later(1440 + 1)
        self.assertIn(("DEN", "MCO"), self.to_learn())
        self.report("DEN", "MCO", nonstop=1)                           # now it flies nonstop
        self.assertNotIn(("DEN", "MCO"), self.to_learn())
        self.assertEqual(self.covered(), [("DEN", "MCO")])
        self.assertEqual(self.row("DEN", "MCO")["misses"], 0)

    def test_a_route_stops_counting_three_weeks_after_its_last_nonstop(self):
        self.report("DEN", "LAS", nonstop=1)
        self.later(DIRECT_DAYS * 1440 - 1)
        self.assertEqual(self.covered(), [("DEN", "LAS")])
        self.later(2)
        self.assertEqual(self.covered(), [])
        self.assertIn(("DEN", "LAS"), self.to_learn())

    def test_a_look_that_failed_waits_an_hour_so_others_get_their_turn(self):
        (first,) = self.ask(1)
        self.assertEqual(first["tier"], "learn")
        self.report(first["origin"], first["destination"], status="nodata")
        self.assertIsNone(self.row(first["origin"], first["destination"]))     # nothing learned from it
        (second,) = self.ask(1)
        self.assertNotEqual((second["origin"], second["destination"]), (first["origin"], first["destination"]))
        self.report(second["origin"], second["destination"], nonstop=0)
        self.later(61)
        (third,) = self.ask(1)
        self.assertEqual((third["origin"], third["destination"]), (first["origin"], first["destination"]))

    def test_turned_off_every_route_is_covered_again(self):
        self.office.update_settings({"direct_only": False})
        self.assertEqual(self.covered(), self.routes)
        self.assertEqual(self.to_learn(), [])
        self.assertNotIn("learn", {r["tier"] for r in self.ask(60)})
        self.assertFalse(self.office.scanner_view()["direct"]["on"])

    def test_the_back_office_shows_where_it_stands(self):
        self.report("DEN", "LAS", nonstop=1)
        self.report("DEN", "MCO", nonstop=0)
        view = self.office.scanner_view()
        total = len(self.routes)
        self.assertEqual(view["direct"], {"on": True, "days": 21, "every": 4, "routes": total,
                                          "known": 1, "unknown": total - 2, "none": 1, "due": total - 2})
        cities = {c["origin"]: c for c in view["cities"]}
        self.assertEqual((cities["DEN"]["routes"], cities["DEN"]["searches"]), (1, 2))
        self.assertEqual((cities["LAX"]["routes"], cities["LAX"]["searches"]), (0, 0))   # still listed
        self.assertEqual(view["popular"], ["DEN-LAS"])
        self.assertEqual(view["tiers"]["popular"]["searches"], 2)
        self.assertEqual(view["tiers"]["all"]["searches"], 0)

    def test_flights_already_on_file_start_it_off(self):
        seen = "2026-12-13T17:00:00+00:00"
        self.office.cache.store_flights([
            {**flight("LAX", "DEN", self.NEXT), "scanned_at": seen},
            {**flight("DEN", "MCO", self.NEXT, "F9 7"), "stops": 1, "stops_text": "1 Stop LAS", "scanned_at": seen},
        ])
        self.assertEqual(self.office.direct_pairs(), set())
        again = BackOffice(db_path=self.db)                  # the program starts again
        again.now = self.office.now
        self.assertEqual(again.direct_pairs(), {("LAX", "DEN"), ("DEN", "LAS"), ("LAS", "MCO")})
        self.report("DEN", "LAX", nonstop=1)
        once_more = BackOffice(db_path=self.db)              # and only the first time
        once_more.now = self.office.now
        self.assertEqual(len(once_more.direct_pairs()), 4)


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
        self.assertEqual(set(state), {"usage", "donations", "scanner", "public_copy", "settings",
                                      "activity", "server"})
        self.assertEqual(state["public_copy"], {"seconds_ago": None})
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
        c.post("/api/admin/settings", json={"scanner_enabled": True, "searches_per_hour": 0}, headers=self.admin)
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

    def test_4b_what_the_scanner_saw_of_nonstop_flying_is_kept(self):
        c, day = self.client, self.server.office.day(1)
        before = c.get("/api/admin/state").json()["scanner"]["direct"]
        self.assertTrue(before["on"])
        result = {"origin": "MCO", "destination": "SEA", "date": day, "status": "ok", "flights": [],
                  "listed": 4, "nonstop": 0, "legs": [["MCO", "DEN"], ["DEN", "SEA"]]}
        c.post("/api/worker/report", json={"worker_id": "t", "results": [result], "seconds": 9}, headers=self.worker)
        after = c.get("/api/admin/state").json()["scanner"]["direct"]
        self.assertEqual((after["known"] - before["known"], after["none"] - before["none"]), (1, 1))
        self.assertIn(("MCO", "DEN"), self.server.office.direct_pairs())

    def test_4c_the_score_card_is_public_and_the_back_office_has_it_too(self):
        c, day = self.client, self.server.office.day(0)
        leaves = (datetime.now(tz=timezone.utc) + timedelta(hours=3)).isoformat()
        direct = [{"date": day, "flight_number": f"F9 {n}", "departure_utc": leaves, "gowild_fare": fare,
                   "standard_fare": 150.0} for n, fare in ((81, 15.41), (82, None), (83, None))]
        result = {"origin": "MCO", "destination": "BOS", "date": day, "status": "ok", "listed": 3, "nonstop": 3,
                  "direct": direct, "legs": [["MCO", "BOS"]],
                  "flights": [{**flight("MCO", "BOS", day, "F9 81"), "standard_fare": 150.0, "departure_utc": leaves}]}
        c.post("/api/worker/report", json={"worker_id": "t", "results": [result], "seconds": 9}, headers=self.worker)
        card = c.get("/api/scorecard").json()
        self.assertEqual((card["days"][0]["flights"], card["days"][0]["seats"], card["fare"]), (3, 1, 16))
        self.assertIn(("MCO", "BOS"), {(e["origin"], e["destination"]) for e in card["examples"]})
        self.assertEqual(c.get("/api/admin/state").json()["scanner"]["score"]["days"][0]["flights"], 3)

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

    def test_5b_the_app_only_lists_flights_up_to_the_fare_cap(self):
        c, day = self.client, self.server.office.day(1)
        flights = [flight("SJU", "MCO", day, "F9 71"),
                   {**flight("SJU", "MCO", day, "F9 72"), "gowild_fare": 30.81, "stops": 1}]
        self.server.office.record_results("t", [{"origin": "SJU", "destination": "MCO", "date": day,
                                                 "status": "ok", "flights": flights}], seconds=5)
        listed = c.get(f"/api/scan-all?origin=SJU&date={day}&auto=1").json()
        self.assertEqual([f["flight_number"] for f in listed["flights"]], ["F9 71"])
        self.assertEqual(listed["count"], 1)
        self.assertEqual(c.get(f"/api/flights?origin=SJU&date={day}&auto=1").json()["count"], 1)
        c.post("/api/admin/settings", json={"max_fare": 0}, headers=self.admin)
        self.assertEqual(c.get(f"/api/scan-all?origin=SJU&date={day}&auto=1").json()["count"], 2)
        c.post("/api/admin/settings", json={"max_fare": 16}, headers=self.admin)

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


class LookupReplyTests(unittest.TestCase):
    def test_reply_carries_what_the_app_shows(self):
        from fastapi.testclient import TestClient
        import server
        data = TestClient(server.app).get("/api/scan-all?origin=DEN&auto=1").json()
        self.assertEqual(set(data["checked"]), {"routes", "newest", "oldest"})
        self.assertIsInstance(data["rechecking"], bool)


class PublicHostTests(unittest.TestCase):
    """A server that the public can reach keeps the back office and the scanners' API private."""

    PUBLIC = {"X-Forwarded-For": "203.0.113.9", "Tailscale-Funnel-Request": "?1"}
    PERSON = {"X-Forwarded-For": "100.64.0.7", "Tailscale-User-Login": "Owner@Example.com"}
    TAGGED = {"X-Forwarded-For": "100.64.0.8"}          # a tagged device: Tailscale names no person

    @classmethod
    def setUpClass(cls):
        from fastapi.testclient import TestClient
        import server
        cls.server = server
        cls.client = TestClient(server.app)

    def setUp(self):
        self.server.PRIVATE_MODE = "tailscale"
        self.server.PRIVATE_LOGINS = frozenset()

    def tearDown(self):
        self.server.PRIVATE_MODE = ""
        self.server.PRIVATE_LOGINS = frozenset()

    def test_who_may_use_the_private_paths(self):
        allowed = self.server.private_request_allowed
        self.assertFalse(allowed({"x-forwarded-for": "203.0.113.9", "tailscale-funnel-request": "?1"}))
        self.assertFalse(allowed({"x-forwarded-for": "203.0.113.9"}))
        self.assertFalse(allowed({"x-forwarded-for": "203.0.113.9", "tailscale-funnel-request": "?1",
                                  "tailscale-user-login": "owner@example.com"}))
        self.assertTrue(allowed({"x-forwarded-for": "100.64.0.7", "tailscale-user-login": "owner@example.com"}))
        self.assertTrue(allowed({}))                     # made on the machine itself
        self.server.PRIVATE_LOGINS = frozenset({"owner@example.com"})
        self.assertTrue(allowed({"x-forwarded-for": "100.64.0.7", "tailscale-user-login": "Owner@Example.com"}))
        self.assertFalse(allowed({"x-forwarded-for": "100.64.0.7", "tailscale-user-login": "other@example.com"}))

    def test_the_public_gets_the_app_but_not_the_back_office_or_scanner_api(self):
        c = self.client
        key = {"X-Worker-Key": config.worker_key()}
        for who in (self.PUBLIC, self.TAGGED):
            for path in ("/admin", "/api/admin/session", "/api/admin/state", "/api/admin/export.csv?what=usage",
                         "/static/admin.js"):
                self.assertEqual(c.get(path, headers=who).status_code, 404, (path, who))
            self.assertEqual(c.post("/api/admin/login", json={"password": "x"}, headers=who).status_code, 404)
            self.assertEqual(c.post("/api/admin/setup", json={"code": "x", "password": "x"}, headers=who).status_code, 404)
            self.assertEqual(c.post("/api/worker/next", json={"worker_id": "w"}, headers={**who, **key}).status_code, 404)
            self.assertEqual(c.post("/api/worker/submit", json={"flights": []}, headers={**who, **key}).status_code, 404)
        for path in ("/", "/landing", "/health", "/api/config", "/api/cities", "/api/scan-all?origin=DEN&auto=1",
                     "/static/manifest.json", "/sw.js"):
            self.assertEqual(c.get(path, headers=self.PUBLIC).status_code, 200, path)
        self.assertEqual(c.post("/api/event", json={"kind": "prompt_shown"}, headers=self.PUBLIC).status_code, 204)

    def test_your_own_people_and_the_machine_itself_still_get_in(self):
        c = self.client
        key = {"X-Worker-Key": config.worker_key()}
        self.assertEqual(c.get("/admin", headers=self.PERSON).status_code, 200)
        self.assertEqual(c.get("/api/admin/session", headers=self.PERSON).status_code, 200)
        self.assertEqual(c.get("/static/admin.js", headers=self.PERSON).status_code, 200)
        self.assertEqual(c.post("/api/worker/next", json={"worker_id": "w"}, headers={**self.PERSON, **key}).status_code, 200)
        self.assertEqual(c.post("/api/worker/next", json={"worker_id": "w"}, headers=self.PERSON).status_code, 401)
        self.assertEqual(c.get("/api/admin/session").status_code, 200)       # no proxy in between

    def test_only_listed_people_when_a_list_is_given(self):
        self.server.PRIVATE_LOGINS = frozenset({"owner@example.com"})
        self.assertEqual(self.client.get("/api/admin/session", headers=self.PERSON).status_code, 200)
        other = {"X-Forwarded-For": "100.64.0.9", "Tailscale-User-Login": "staff@example.com"}
        self.assertEqual(self.client.get("/api/admin/session", headers=other).status_code, 404)

    def test_off_by_default(self):
        self.server.PRIVATE_MODE = ""
        self.assertEqual(self.client.get("/api/admin/session", headers=self.PUBLIC).status_code, 200)


class ScannerOnlyTests(unittest.TestCase):
    """This PC runs only the scanner when the server lives on another machine."""

    def setUp(self):
        self.path = Path(_TMP) / f"remote-{self.id().split('.')[-1]}.json"
        self.saved = config.REMOTE_PATH
        config.REMOTE_PATH = self.path

    def tearDown(self):
        config.REMOTE_PATH = self.saved

    def test_no_file_means_the_server_is_here(self):
        import run_local
        self.assertIsNone(config.remote())
        children, what = run_local.planned_children("python", {})
        self.assertEqual([name for name, _args, _env in children], ["server", "scanner"])
        self.assertTrue(children[1][2]["GOWILD_SERVER"].startswith("http://127.0.0.1:"))
        self.assertNotIn("GOWILD_WORKER_KEY", children[1][2])
        self.assertIn("uvicorn", children[0][1])

    def test_a_remote_server_means_scanner_only_with_its_key(self):
        import run_local
        config.save_remote("https://pi.example.ts.net/", "key-123")
        self.assertEqual(config.remote(), {"server": "https://pi.example.ts.net", "worker_key": "key-123"})
        children, what = run_local.planned_children("python", {"PATH": "x"})
        self.assertEqual([name for name, _args, _env in children], ["scanner"])
        env = children[0][2]
        self.assertEqual(env["GOWILD_SERVER"], "https://pi.example.ts.net")
        self.assertEqual(env["GOWILD_WORKER_KEY"], "key-123")
        self.assertIn("scanner only", what)
        self.assertNotIn("key-123", what)

    def test_a_bad_file_is_ignored(self):
        for text in ("not json", '{"server": "http://example.com", "worker_key": "k"}',
                     '{"server": "https://pi.example.ts.net"}', '{"worker_key": "k"}'):
            self.path.write_text(text, "utf-8")
            self.assertIsNone(config.remote(), text)

    def test_password_length_rule_can_be_lowered_but_not_below_six(self):
        import backoffice
        for value, expected in ((None, 10), ("6", 6), ("3", 6), ("12", 12), ("abc", 10), ("", 10)):
            if value is None:
                os.environ.pop("GOWILD_MIN_PASSWORD", None)
            else:
                os.environ["GOWILD_MIN_PASSWORD"] = value
            try:
                self.assertEqual(backoffice._min_password(), expected, value)
            finally:
                os.environ.pop("GOWILD_MIN_PASSWORD", None)


class PublicCopyCase(unittest.TestCase):
    """A private server ("home") and a public copy, each with its own database, and the
    carrier that goes between them. Nothing here touches the network: the carrier's requests
    are handed straight to the two back offices, through JSON, as they would arrive."""

    DAY = "2026-12-13"

    def setUp(self):
        self.name = self.id().split(".")[-1]
        self.clock = datetime(2026, 12, 13, 18, 0, tzinfo=timezone.utc)
        self.home = self.office("home")
        self.public = self.office("public", mirror=True)
        self.sent = []
        import mirror_relay
        self.carrier = mirror_relay.Carrier("https://home.example", "worker-key",
                                            "https://public.example", "m" * 43, send=self.send)

    def office(self, name, mirror=False):
        office = BackOffice(db_path=os.path.join(_TMP, f"{name}-{self.name}.db"), mirror=mirror)
        office.now = lambda: self.clock
        office.day = lambda offset=0: (datetime(2026, 12, 13) + timedelta(days=offset)).strftime("%Y-%m-%d")
        return office

    def send(self, url, payload, headers, timeout):
        payload = json.loads(json.dumps(payload))
        self.sent.append(url.rsplit("/", 1)[-1])
        if url == "https://home.example/api/worker/export":
            reply = self.home.mirror_export(payload.get("after"), payload.get("dataset") or "",
                                            payload.get("limit"))
        elif url == "https://home.example/api/worker/usage":
            reply = self.home.mirror_usage(payload["source"], payload["usage"], payload["looking"])
        elif url == "https://public.example/api/mirror/sync":
            reply = self.public.mirror_apply(payload)
        else:
            raise AssertionError(url)
        return json.loads(json.dumps(reply))

    def later(self, minutes):
        self.clock += timedelta(minutes=minutes)

    def scan(self, origin, dest, numbers=(), date=None):
        """The scanner at home checks one route and finds these flights."""
        date = date or self.DAY
        self.home.record_results("pc", [{
            "origin": origin, "destination": dest, "date": date, "status": "ok",
            "flights": [flight(origin, dest, date, n) for n in numbers]}], seconds=5)

    def shown(self, office, origin="DEN", date=None):
        """What the app would list, and when it says the city was last checked."""
        flights = office.cache.get_flights(origin, date or self.DAY, max_age_minutes=600)
        return (sorted((f["destination"], f["flight_number"], f["scanned_at"]) for f in flights),
                office.cache.scan_summary(origin, date or self.DAY))


class PublicCopyTests(PublicCopyCase):
    def test_the_public_copy_shows_the_same_flights_and_check_times(self):
        self.scan("DEN", "LAS", ["F9 1", "F9 2"])
        self.scan("DEN", "LAX")                              # checked, nothing found
        self.scan("LAS", "DEN", ["F9 3"])
        result = self.carrier.round_trip()
        self.assertEqual((result["routes"], result["flights"], result["from_scratch"]), (3, 3, True))
        self.assertEqual(self.shown(self.public), self.shown(self.home))
        self.assertEqual(self.shown(self.public)[1]["routes"], 2)
        self.assertEqual(len(self.shown(self.public)[0]), 2)
        self.assertEqual(self.shown(self.public, "LAS"), self.shown(self.home, "LAS"))

    def test_only_what_changed_travels_and_sold_out_flights_go(self):
        self.scan("DEN", "LAS", ["F9 1", "F9 2"])
        self.scan("DEN", "LAX", ["F9 9"])
        self.carrier.round_trip()
        self.assertEqual(self.carrier.round_trip()["routes"], 0)
        self.later(5)
        self.scan("DEN", "LAS", ["F9 2"])                    # F9 1 has sold out
        result = self.carrier.round_trip()
        self.assertEqual((result["routes"], result["flights"], result["from_scratch"]), (1, 1, False))
        self.assertEqual(self.shown(self.public), self.shown(self.home))
        self.assertEqual([f[:2] for f in self.shown(self.public)[0]], [("LAS", "F9 2"), ("LAX", "F9 9")])

    def test_a_long_list_goes_in_pieces(self):
        for i, dest in enumerate(("LAS", "LAX", "MCO", "ATL", "PHX")):
            self.scan("DEN", dest, [f"F9 {i}"])
        self.carrier.piece = 2
        result = self.carrier.round_trip()
        self.assertEqual((result["routes"], result["flights"]), (5, 5))
        self.assertEqual(self.sent.count("export"), 3)
        self.assertEqual(self.shown(self.public), self.shown(self.home))

    def test_a_restarted_public_copy_is_given_the_whole_list_again(self):
        self.scan("DEN", "LAS", ["F9 1"])
        self.scan("DEN", "LAX", ["F9 2"])
        self.carrier.round_trip()
        self.public = self.office("public-again", mirror=True)   # a free host forgets everything
        self.assertEqual(self.shown(self.public)[0], [])
        self.scan("DEN", "MCO", ["F9 3"])
        result = self.carrier.round_trip()                   # the carrier still thinks it is up to date
        self.assertEqual((result["routes"], result["from_scratch"]), (3, True))
        self.assertEqual(self.shown(self.public), self.shown(self.home))

    def test_a_new_database_at_home_starts_the_public_copy_over(self):
        self.scan("DEN", "LAS", ["F9 1"])
        self.carrier.round_trip()
        self.home = self.office("home-again")
        self.scan("DEN", "LAX", ["F9 2"])
        self.carrier.round_trip()
        self.assertEqual([f[:2] for f in self.shown(self.public)[0]], [("LAX", "F9 2")])
        self.assertEqual(self.shown(self.public), self.shown(self.home))

    def test_an_update_that_is_out_of_step_is_refused(self):
        self.scan("DEN", "LAS", ["F9 1"])
        self.carrier.round_trip()
        before = self.shown(self.public)
        state = self.public.mirror_state()
        reply = self.public.mirror_apply({
            "dataset": state["dataset"], "after": state["cursor"] + 7, "cursor": state["cursor"] + 9,
            "reset": False, "routes": [{"origin": "DEN", "destination": "LAS", "date": self.DAY,
                                         "scanned_at": "2026-12-13T18:00:00+00:00", "flights": []}]})
        self.assertFalse(reply["applied"])
        self.assertEqual(reply["cursor"], state["cursor"])
        self.assertEqual(self.shown(self.public), before)

    def test_junk_handed_to_the_public_copy_is_dropped(self):
        at = "2026-12-13T18:00:00+00:00"
        good = flight("DEN", "LAS", self.DAY, "F9 1")
        reply = self.public.mirror_apply({"dataset": "d1", "after": 0, "cursor": 5, "reset": True, "routes": [
            {"origin": "DEN", "destination": "LAS", "date": self.DAY, "scanned_at": at,
             "flights": [good, "nope", dict(good, flight_number="X" * 500, gowild_fare="<b>", stops="2")]},
            {"origin": "den", "destination": "LAS", "date": self.DAY, "scanned_at": at, "flights": [good]},
            {"origin": "DEN", "destination": "LAX", "date": "tomorrow", "scanned_at": at, "flights": [good]},
            {"origin": "DEN", "destination": "MCO", "date": self.DAY, "scanned_at": "soon", "flights": [good]},
            "nope", None,
        ]})
        self.assertTrue(reply["applied"])
        flights = self.public.cache.get_flights("DEN", self.DAY, max_age_minutes=600)
        self.assertEqual({f["destination"] for f in flights}, {"LAS"})
        self.assertEqual(sorted(len(f["flight_number"]) for f in flights), [4, 60])
        odd = next(f for f in flights if len(f["flight_number"]) == 60)
        self.assertEqual((odd["gowild_fare"], odd["stops"]), (None, 0))
        self.assertEqual(self.public.cache.route_count(), 1)

    def test_what_people_do_on_the_public_copy_is_counted_at_home_once(self):
        self.assertEqual(self.home.public_copy_view(), {"seconds_ago": None})   # never fed one
        for _ in range(3):
            self.public.record_lookup("DEN", "device-aaaaaaaa")
        self.public.record_lookup("LAS", "device-bbbbbbbb")
        self.public.record_event("prompt_shown")
        result = self.carrier.round_trip()
        self.assertEqual((result["lookups"], result["events"]), (4, 1))
        usage = self.home.usage()
        self.assertEqual(usage["today"], {"lookups": 4, "people": 2})
        self.assertEqual(usage["top_origins"][0], {"origin": "DEN", "lookups": 3})
        self.assertEqual(usage["prompt_30d"]["prompt_shown"], 1)
        self.assertEqual(self.carrier.round_trip()["lookups"], 0)        # the same totals again
        self.assertEqual(self.home.public_copy_view(), {"seconds_ago": 0})
        self.later(10)
        self.assertEqual(self.home.public_copy_view(), {"seconds_ago": 600})
        self.assertEqual(self.home.usage()["today"], {"lookups": 4, "people": 2})
        self.public.record_lookup("DEN", "device-aaaaaaaa")
        self.public.record_lookup("DEN", "device-cccccccc")
        self.assertEqual(self.carrier.round_trip()["lookups"], 2)
        self.assertEqual(self.home.usage()["today"], {"lookups": 6, "people": 3})

    def test_counts_carry_on_after_the_public_copy_restarts(self):
        self.home.record_lookup("DEN", "device-at-home-1")               # looked up on the private link
        for _ in range(3):
            self.public.record_lookup("DEN", "device-aaaaaaaa")
        self.carrier.round_trip()
        self.public = self.office("public-again", mirror=True)           # its counters start from zero
        for _ in range(2):
            self.public.record_lookup("DEN", "device-aaaaaaaa")
        self.carrier.round_trip()
        self.assertEqual(self.home.usage()["today"], {"lookups": 6, "people": 2})

    def test_a_city_looked_up_on_the_public_copy_moves_up_the_line_at_home(self):
        self.home.set_markets(MARKETS)
        self.home.update_settings({"scanner_enabled": True, "popular_routes": 0, "direct_only": False})
        self.public.record_lookup("LAS", "device-aaaaaaaa")
        self.assertEqual(self.carrier.round_trip()["cities"], 1)
        self.assertEqual(set(self.home.looking_at()), {"LAS"})
        batch = self.home.next_batch("pc", 4)["routes"]
        self.assertEqual({(r["tier"], r["origin"]) for r in batch}, {("wanted", "LAS")})

    def test_the_public_copy_says_when_a_city_is_being_rechecked(self):
        self.home.set_markets(MARKETS)
        self.home.update_settings({"scanner_enabled": True})
        self.public.record_lookup("LAS", "device-aaaaaaaa")
        self.carrier.round_trip()
        self.assertFalse(self.public.rechecking("LAS"))      # no scanner has been heard from at home
        self.home.next_batch("pc", 1)
        self.carrier.round_trip()
        self.assertTrue(self.public.rechecking("LAS"))
        self.assertFalse(self.public.rechecking("DEN"))      # nobody looked DEN up
        self.later(6)                                        # the carrier has gone quiet
        self.assertFalse(self.public.rechecking("LAS"))
        self.home.next_batch("pc", 1)
        self.home.update_settings({"scanner_enabled": False})
        self.carrier.round_trip()
        self.assertFalse(self.public.rechecking("LAS"))

    def test_the_public_copy_follows_the_settings_the_app_shows_and_no_others(self):
        self.home.update_settings({"donate_url": "https://example.com/give", "donate_amount": 20,
                                   "max_age_minutes": 90, "tabs": 6, "scanner_enabled": True})
        self.carrier.round_trip()
        s = self.public.settings()
        self.assertEqual((s["donate_url"], s["donate_amount"], s["max_age_minutes"]),
                         ("https://example.com/give", 20, 90))
        self.assertEqual((s["tabs"], s["scanner_enabled"]), (4, False))

    def test_usage_reports_are_checked_before_they_are_counted(self):
        with self.assertRaises(ValueError):
            self.home.mirror_usage("not a source!", {})
        added = self.home.mirror_usage("copy-1", {
            self.DAY: {"lookups": {"DEN": 2, "XNA": 5, "den": 5, "LAS": -3, "LAX": "7", "MCO": True},
                       "devices": {"0123456789abcdef": 2, "short": 9, "ZZZZZZZZZZZZZZZZ": 9},
                       "events": {"prompt_shown": 1, "made_up": 4}},
            "2026-11-01": {"lookups": {"DEN": 50}},          # far too old
            "2027-01-01": {"lookups": {"DEN": 50}},          # not here yet
            "whenever": {"lookups": {"DEN": 50}},
        }, {"LAS": "2026-12-13T17:50:00+00:00", "XNA": "2026-12-13T17:50:00+00:00",
            "DEN": "2026-12-13T09:00:00+00:00", "LAX": "soon", "MCO": "2026-12-13T23:00:00+00:00"})
        self.assertEqual(added, {"lookups": 2, "device_lookups": 2, "events": 1, "cities": 2})
        self.assertEqual(self.home.usage()["today"], {"lookups": 2, "people": 1})
        looking = self.home.looking_at()
        self.assertEqual(set(looking), {"LAS", "MCO"})
        self.assertEqual(looking["MCO"], "2026-12-13T18:00:00+00:00")   # a time still to come is "now"

    def test_the_public_copy_goes_by_the_private_servers_clock(self):
        public = BackOffice(db_path=os.path.join(_TMP, f"clock-{self.name}.db"), mirror=True)
        public.now = lambda: datetime(2026, 12, 14, 3, 0, tzinfo=timezone.utc)   # 9 pm in Chicago
        public.mirror_apply({"clock": {"utc_offset": -360}})
        self.assertEqual((public.day(), public.day(1)), ("2026-12-13", "2026-12-14"))
        public.mirror_apply({"clock": {"utc_offset": 99999}})            # nonsense is ignored
        self.assertEqual(public.day(), "2026-12-13")
        again = BackOffice(db_path=os.path.join(_TMP, f"clock-{self.name}.db"), mirror=True)
        again.now = public.now
        self.assertEqual(again.day(), "2026-12-13")                      # remembered across a restart


class FareCapTests(PublicCopyCase):
    """The app only shows flights up to a fare: $16 to start, which is the nonstops."""

    def scan_mixed(self):
        """DEN to LAS has a nonstop at $15.41 and two with a layover at $30.81 and $25.21."""
        flights = [flight("DEN", "LAS", self.DAY, "F9 1"),
                   {**flight("DEN", "LAS", self.DAY, "F9 2"), "gowild_fare": 30.81, "stops": 1, "stops_text": "1 Stop PHX"},
                   {**flight("DEN", "LAS", self.DAY, "F9 3"), "gowild_fare": 25.21, "stops": 1, "stops_text": "1 Stop SLC"}]
        return self.home.record_results("pc", [{"origin": "DEN", "destination": "LAS", "date": self.DAY,
                                                 "status": "ok", "flights": flights}], seconds=5)

    def numbers(self, office, cap="setting"):
        cap = office.fare_cap() if cap == "setting" else cap
        return sorted(f["flight_number"] for f in office.cache.get_flights("DEN", self.DAY, 600, max_fare=cap))

    def test_sixteen_dollars_to_start_and_zero_means_no_cap(self):
        self.assertEqual(self.home.settings()["max_fare"], 16)
        self.assertEqual(self.home.fare_cap(), 16.0)
        self.home.update_settings({"max_fare": 0})
        self.assertIsNone(self.home.fare_cap())

    def test_dearer_flights_are_kept_but_not_shown_or_counted(self):
        reply = self.scan_mixed()
        self.assertEqual((reply["ok"], reply["stored"]), (1, 1))          # one flight the app shows
        self.assertEqual(self.numbers(self.home), ["F9 1"])
        self.assertEqual(self.numbers(self.home, cap=None), ["F9 1", "F9 2", "F9 3"])   # all still on file
        self.assertEqual(self.home.scanner_view()["flights_shown"]["today"], 1)
        self.home.update_settings({"max_fare": 26})
        self.assertEqual(self.numbers(self.home), ["F9 1", "F9 3"])
        self.assertEqual(self.home.scanner_view()["flights_shown"]["today"], 2)

    def test_a_route_with_only_layover_flights_is_not_a_hit(self):
        dear = {**flight("DEN", "LAX", self.DAY, "F9 9"), "gowild_fare": 30.81, "stops": 1}
        self.home.record_results("pc", [{"origin": "DEN", "destination": "LAX", "date": self.DAY,
                                         "status": "ok", "flights": [dear]}], seconds=5)
        self.scan_mixed()
        hits = {(r["origin"], r["destination"]): r["hits"] for r in self.home._conn().execute(
            "SELECT origin, destination, hits FROM route_stats")}
        self.assertEqual(hits, {("DEN", "LAX"): 0, ("DEN", "LAS"): 1})

    def test_the_public_copy_only_gets_what_is_shown(self):
        self.scan_mixed()
        result = self.carrier.round_trip()
        self.assertEqual((result["routes"], result["flights"]), (1, 1))
        self.assertEqual(self.numbers(self.public, cap=None), ["F9 1"])   # the others never left home
        self.assertEqual(self.public.settings()["max_fare"], 16)

    def test_a_new_cap_makes_the_public_copy_start_over(self):
        self.scan_mixed()
        self.carrier.round_trip()
        self.assertEqual(self.carrier.round_trip()["routes"], 0)          # nothing new: nothing travels
        self.home.update_settings({"max_fare": 0})
        result = self.carrier.round_trip()
        self.assertTrue(result["from_scratch"])
        self.assertEqual(self.numbers(self.public, cap=None), ["F9 1", "F9 2", "F9 3"])
        self.home.update_settings({"max_fare": 16})
        self.assertTrue(self.carrier.round_trip()["from_scratch"])
        self.assertEqual(self.numbers(self.public, cap=None), ["F9 1"])
        self.assertEqual(self.carrier.round_trip()["routes"], 0)


class ScoreCardTests(PublicCopyCase):
    """The score card: of the nonstop flights checked, how many have a GoWild seat at $16 or less."""

    def listed(self, number, fare=None, leaves="2026-12-13T23:00:00Z", standard=120.0, date=None):
        """One nonstop flight as the scanner passes it on; no fare means no GoWild seat."""
        return {"date": date or self.DAY, "flight_number": number, "departure_time": "5:00 PM",
                "arrival_time": "7:00 PM", "departure_utc": leaves, "duration": "2 hrs",
                "gowild_fare": fare, "standard_fare": standard, "seats": None}

    def search(self, origin, dest, direct, date=None, office=None):
        """The scanner checks a route and passes on the nonstop flights the page listed."""
        date = date or self.DAY
        found = [{**flight(origin, dest, date, d["flight_number"]), "gowild_fare": d["gowild_fare"],
                  "standard_fare": d["standard_fare"], "departure_utc": d["departure_utc"]}
                 for d in direct if d["gowild_fare"]]
        return (office or self.home).record_results("pc", [{
            "origin": origin, "destination": dest, "date": date, "status": "ok", "flights": found,
            "listed": len(direct), "nonstop": len(direct), "direct": direct, "legs": []}], seconds=5)

    def today(self, office=None):
        return (office or self.home).scorecard()["days"][0]

    def checked(self, office=None):
        """How many nonstop flights the score card counts for today and for tomorrow."""
        return [d["flights"] for d in (office or self.home).scorecard()["days"]]

    def test_it_counts_seats_against_every_nonstop_flight_checked(self):
        self.search("DEN", "LAS", [self.listed("F9 1", 15.41), self.listed("F9 2"), self.listed("F9 3", 15.41)])
        self.search("DEN", "LAX", [self.listed("F9 4"), self.listed("F9 5")])
        card = self.home.scorecard()
        self.assertEqual([(d["date"], d["flights"], d["seats"], d["routes"]) for d in card["days"]],
                         [("2026-12-13", 5, 2, 2), ("2026-12-14", 0, 0, 0)])
        self.assertEqual((card["fare"], card["min_flights"], card["checked_at"]), (16, 10, iso(self.clock)))

    def test_it_counts_the_seats_for_each_departure_city(self):
        self.search("DEN", "LAS", [self.listed("F9 1", 15.41), self.listed("F9 2")])
        self.search("DEN", "LAX", [self.listed("F9 3", 15.41)])
        self.search("LAS", "DEN", [self.listed("F9 4"), self.listed("F9 5")])
        self.search("MCO", "ATL", [self.listed("F9 6", 15.41)])
        self.search("ZZZ", "DEN", [self.listed("F9 7", 15.41), self.listed("F9 8", 15.41), self.listed("F9 9", 15.41)])
        cities = [{"origin": "ZZZ", "name": "ZZZ", "flights": 3, "seats": 3},        # most seats first
                  {"origin": "DEN", "name": "Denver", "flights": 3, "seats": 2},
                  {"origin": "MCO", "name": "Orlando", "flights": 1, "seats": 1},
                  {"origin": "LAS", "name": "Las Vegas", "flights": 2, "seats": 0}]
        self.assertEqual(self.today()["cities"], cities)
        self.assertEqual(self.home.scorecard()["days"][1]["cities"], [])
        self.carrier.round_trip()
        self.assertEqual(self.today(self.public)["cities"], cities)               # the public copy has them too

    def test_it_says_when_a_search_last_worked(self):
        self.assertIsNone(self.home.scorecard()["last_check"])
        self.search("DEN", "LAS", [])
        self.assertIsNotNone(parse_iso(self.home.scorecard()["last_check"]))
        self.carrier.round_trip()
        self.assertEqual(self.public.scorecard()["last_check"], self.home.scorecard()["last_check"])

    def test_a_seat_over_the_fare_shown_does_not_count(self):
        self.search("DEN", "CUN", [self.listed("F9 1", 89.50), self.listed("F9 2", 15.41)])
        self.assertEqual((self.today()["flights"], self.today()["seats"]), (2, 1))
        self.home.update_settings({"max_fare": 0})                    # every GoWild seat counts
        self.assertEqual(self.today()["seats"], 2)
        self.assertIsNone(self.home.scorecard()["fare"])

    def test_flights_that_have_left_or_were_checked_too_long_ago_drop_out(self):
        self.search("DEN", "LAS", [self.listed("F9 1", 15.41, leaves="2026-12-13T19:00:00Z"),
                                   self.listed("F9 2", 15.41, leaves="2026-12-13T23:00:00Z")])
        self.assertEqual((self.today()["flights"], self.today()["seats"]), (2, 2))
        self.later(90)                                                # 19:30: the first has gone
        self.assertEqual((self.today()["flights"], self.today()["seats"]), (1, 1))
        self.later(600)                                               # checked more than 10 hours ago
        self.assertEqual(self.today()["flights"], 0)

    def test_a_new_search_replaces_what_was_listed_for_that_route_and_day(self):
        self.search("DEN", "LAS", [self.listed("F9 1", 15.41), self.listed("F9 2", 15.41)])
        self.later(30)
        self.search("DEN", "LAS", [self.listed("F9 1"), self.listed("F9 3")])     # one sold out, one new
        self.assertEqual((self.today()["flights"], self.today()["seats"]), (2, 0))
        self.home.record_results("old", [{"origin": "DEN", "destination": "LAS", "date": self.DAY,
                                          "status": "ok", "flights": []}], seconds=5)   # an older scanner
        self.assertEqual(self.today()["flights"], 2)                  # says nothing, changes nothing

    def test_junk_in_the_list_is_left_out(self):
        junk = [self.listed("F9 1", 15.41), "x", {"flight_number": ""}, self.listed("F9 9", date="2026-12-20"),
                {**self.listed("F9 2"), "gowild_fare": "free", "seats": True, "standard_fare": float("inf")},
                self.listed("F9 "), self.listed("F9 ")]      # two flights the page gave no number for
        self.home.record_results("pc", [{"origin": "DEN", "destination": "LAS", "date": self.DAY, "status": "ok",
                                         "flights": [], "direct": junk}], seconds=5)
        rows = [tuple(r) for r in self.home._conn().execute(
            "SELECT flight_number, gowild_fare, standard_fare, seats FROM direct_flights ORDER BY flight_number")]
        self.assertEqual(rows, [("? 6", None, 120.0, None), ("? 7", None, 120.0, None),
                                ("F9 1", 15.41, 120.0, None), ("F9 2", None, None, None)])

    def test_real_fares_to_show_are_the_biggest_savings_one_a_route(self):
        self.search("DEN", "LAS", [self.listed("F9 1", 15.41, standard=99.0), self.listed("F9 2", 15.41, standard=180.0)])
        self.search("DEN", "ATL", [self.listed("F9 3", 15.41, standard=445.0)])
        self.search("DEN", "CUN", [self.listed("F9 4", 89.5, standard=500.0)])    # not shown in the app
        examples = self.home.scorecard()["examples"]
        self.assertEqual([(e["origin"], e["destination"], e["standard_fare"], e["gowild_fare"]) for e in examples],
                         [("DEN", "ATL", 445.0, 15.41), ("DEN", "LAS", 180.0, 15.41)])

    def test_the_public_copy_is_sent_the_counts_and_works_out_the_fares_itself(self):
        self.assertEqual(self.checked(self.public), [0, 0])           # nothing sent yet
        self.search("DEN", "LAS", [self.listed("F9 1", 15.41, standard=180.0), self.listed("F9 2")])
        self.carrier.round_trip()
        card = self.public.scorecard()
        self.assertEqual(card["days"][0], {"date": "2026-12-13", "flights": 2, "seats": 1, "routes": 1, "cities": [
            {"origin": "DEN", "name": "Denver", "flights": 2, "seats": 1}]})
        self.assertEqual(card["checked_at"], iso(self.clock))
        self.assertEqual([(e["origin"], e["destination"]) for e in card["examples"]], [("DEN", "LAS")])
        self.assertEqual(self.public._conn().execute("SELECT COUNT(*) FROM direct_flights").fetchone()[0], 0)
        self.later(601)                                               # the carrier has been gone ten hours
        self.assertEqual(self.checked(self.public), [0, 0])
        self.assertIsNone(self.public.scorecard()["checked_at"])

    def test_the_public_copy_matches_the_counts_to_its_own_today_and_tomorrow(self):
        self.search("DEN", "LAS", [self.listed("F9 1", 15.41, leaves="2026-12-15T02:00:00Z", date="2026-12-14"),
                                   self.listed("F9 2", leaves="2026-12-15T03:00:00Z", date="2026-12-14")],
                    date="2026-12-14")
        self.carrier.round_trip()
        self.assertEqual(self.checked(self.public), [0, 2])           # tomorrow's flights
        self.later(540)                                               # past midnight, carrier away since
        self.public.day = lambda offset=0: (datetime(2026, 12, 14) + timedelta(days=offset)).strftime("%Y-%m-%d")
        days = self.public.scorecard()["days"]
        self.assertEqual([(d["date"], d["flights"], d["seats"]) for d in days],
                         [("2026-12-14", 2, 1), ("2026-12-15", 0, 0)])  # the same flights are today's now

    def test_the_public_copy_takes_only_a_well_formed_score(self):
        clean = BackOffice._clean_score
        good = {"days": [{"date": "2026-12-13", "flights": 78, "seats": 24, "routes": 30,
                          "cities": [{"origin": "DEN", "flights": 21, "seats": 9}]}], "checked_at": iso(self.clock)}
        self.assertEqual(clean({**good, "extra": "x"}), good)
        day = good["days"][0]
        junk = ["x", {"origin": "denver", "flights": 3, "seats": 1}, {"origin": "LAS", "flights": 2, "seats": 5},
                {"origin": "MCO", "flights": 0, "seats": 0}, {"origin": "ATL", "flights": "4", "seats": 1},
                {"origin": "PHX", "flights": 4, "seats": 1, "name": "<b>Phoenix</b>"}]
        self.assertEqual(clean({"days": [{**day, "cities": junk}]})["days"][0]["cities"],
                         [{"origin": "PHX", "flights": 4, "seats": 1}])          # only the well-formed one, no name
        self.assertEqual(clean({"days": [{k: v for k, v in day.items() if k != "cities"}]})["days"][0]["cities"], [])
        for bad in (None, {}, {"days": "x"}, {"days": [{"date": "soon", "flights": 1, "seats": 0, "routes": 1}]},
                    {"days": [{"date": "2026-12-13", "flights": 5, "seats": 9, "routes": 1}]},
                    {"days": [{"date": "2026-12-13", "flights": "5", "seats": 1, "routes": 1}]},
                    {"days": [{"date": "2026-12-13", "flights": True, "seats": 0, "routes": 1}]}):
            self.assertIsNone(clean(bad), bad)
        self.assertIsNone(clean({**good, "checked_at": "yesterday"})["checked_at"])
        self.public.mirror_apply({"score": {"days": "junk"}})
        self.assertEqual(self.checked(self.public), [0, 0])

    def test_old_days_are_cleared_out(self):
        self.search("DEN", "LAS", [self.listed("F9 1", 15.41, date="2026-12-10")], date="2026-12-10")
        self.search("DEN", "LAS", [self.listed("F9 2", 15.41)])
        self.home.prune()
        self.assertEqual([r[0] for r in self.home._conn().execute("SELECT date FROM direct_flights")], ["2026-12-13"])


class StandbyTests(PublicCopyCase):
    """A backup on another internet line: it waits while home works, carries on when home goes
    dark, and hands back. Only one place may ever work at a time."""

    def setUp(self):
        super().setUp()
        self.clock = datetime.now(tz=timezone.utc)       # flights are stamped with the real time
        self.keys = {"first": "f" * 43, "second": "s" * 43}
        path = Path(_TMP) / f"standby-{self.name}.sha256"
        path.write_text("# in line\n" + "".join(
            f"{name} {config.key_fingerprint(key)}\n" for name, key in self.keys.items()) + "bad line here\n", "utf-8")
        self.addCleanup(setattr, config, "STANDBY_KEYS_PATH", config.STANDBY_KEYS_PATH)
        config.STANDBY_KEYS_PATH = path
        self.home_up = self.site_up = True
        self.home.update_settings({"scanner_enabled": True, "direct_only": False, "popular_routes": 2})
        self.home.set_markets(MARKETS)
        self.backup = self.standby("first")

    def standby(self, name):
        import standby
        office = BackOffice(db_path=os.path.join(_TMP, f"{name}-{self.name}.db"), standby=True)
        office.now, office.day = (lambda: self.clock), self.home.day
        return standby.Standby(office, name, self.keys[name], "https://home.example", "https://public.example",
                               send=self.post, clock=lambda: self.clock.timestamp())

    def post(self, url, payload, headers, timeout):
        import urllib.error
        payload = json.loads(json.dumps(payload))
        at_home = url == "https://home.example/api/worker/standby"
        if not (self.home_up if at_home else self.site_up):
            raise urllib.error.URLError("dark")
        place, name = config.standby_for(headers["X-Standby-Key" if at_home else "X-Mirror-Key"])
        reply = (self.home.standby_sync(name, place, payload) if at_home
                 else self.public.mirror_apply(payload, place=place))
        return json.loads(json.dumps(reply))

    def minutes(self, n, *backups, carrier=True):
        for _ in range(n):
            self.later(1)
            if self.home_up:
                self.home._meta_set("worker_seen", {"id": "pc", "at": iso(self.clock)})
                if carrier:
                    self.carrier.round_trip()
            for backup in backups or (self.backup,):
                backup.round()

    def next(self, backup=None):
        return (backup or self.backup).ask("/api/worker/next", {})

    def numbers(self, office, origin="DEN"):
        return sorted(f[1] for f in self.shown(office, origin)[0])

    def test_it_waits_and_keeps_a_copy_while_home_works(self):
        self.scan("DEN", "LAS", ["F9 1"])
        self.minutes(30)
        self.assertFalse(self.backup.feeding)
        self.assertEqual(self.next()["routes"], [])
        self.assertEqual(self.shown(self.backup.office), self.shown(self.home))
        self.assertEqual(self.backup.office.settings(), self.home.settings())
        self.assertEqual(self.public.mirror_health()["fed_by"], "home")
        first, second = self.home.scanner_view()["backups"]           # what the back office shows
        self.assertEqual((first["name"], first["place"], first["feeding"], first["cover"]), ("first", 1, False, None))
        self.assertLess(first["seconds_ago"], 600)
        self.assertEqual((second["name"], second["seconds_ago"]), ("second", None))
        self.backup.name = "shed-pi"                                  # its own name is told to home only
        self.backup.exchange()
        self.assertEqual(self.home.standby_view()[0]["name"], "shed-pi")

    def test_the_published_list_of_backups_is_well_formed_and_names_no_place(self):
        path = Path(config.APP_DIR) / "deploy" / "mirror" / "standby-keys.sha256"
        config.STANDBY_KEYS_PATH = path
        lines = [line for line in path.read_text("utf-8").splitlines() if line and not line.startswith("#")]
        self.assertEqual([name for name, _ in config.standbys()], [f"backup-{i}" for i in range(1, len(lines) + 1)])

    def test_it_takes_over_when_home_goes_dark_and_hands_back_what_it_found(self):
        self.scan("DEN", "LAS", ["F9 1"])
        self.minutes(6)
        self.home_up = False
        self.minutes(9)
        self.assertFalse(self.backup.feeding)                         # not yet ten minutes
        self.minutes(3)
        self.assertTrue(self.backup.feeding and self.backup.searching())
        self.assertEqual(self.public.mirror_health()["fed_by"], "backup")
        self.assertEqual(self.numbers(self.public), ["F9 1"])         # the public list did not blink
        plan = self.next()
        self.assertEqual((len(plan["routes"]), plan["tabs"]), (1, 1))
        r = {k: plan["routes"][0][k] for k in ("origin", "destination", "date")}
        self.backup.ask("/api/worker/report", {"seconds": 9, "results": [
            {**r, "status": "ok", "flights": [flight(r["origin"], r["destination"], r["date"], "F9 77")]}]})
        self.assertEqual(self.next()["routes"], [])                   # the same hourly limit
        self.minutes(1)
        found = lambda office: "F9 77" in [f["flight_number"] for f in office.cache.get_flights(r["origin"], r["date"], 600)]
        self.assertTrue(found(self.public))
        self.home_up = True
        self.minutes(3)
        self.assertFalse(self.backup.feeding or self.backup.searching())
        self.assertEqual(self.public.mirror_health()["fed_by"], "home")
        self.assertTrue(found(self.home) and found(self.public))      # nothing lost on the way back
        self.assertEqual(self.home._meta_get("limit_last"), self.backup.office._meta_get("limit_last"))
        self.assertIn("first covered from", " ".join(a["detail"] for a in self.home.activity()))
        self.assertEqual(len([a for a in self.home.activity() if a["kind"] == "backup"]), 1)

    def test_a_pause_is_not_an_outage_and_goes_along_when_there_is_one(self):
        for _ in range(3):
            self.home._after_batch(0, 1, 0)                           # refused three times: 40 minutes
        self.minutes(30)
        self.assertFalse(self.backup.feeding)
        for _ in range(2):
            self.home._after_batch(0, 1, 0)                           # 160 minutes
        self.minutes(6)
        self.home_up = False
        self.minutes(12)
        self.assertTrue(self.backup.feeding)
        self.assertEqual(self.next()["routes"], [])
        self.assertIn("paused_until", self.next())

    def test_the_switch_at_home_counts_here_too(self):
        self.home.update_settings({"scanner_enabled": False})
        self.minutes(6)
        self.home_up = False
        self.minutes(12)
        self.assertTrue(self.backup.feeding)
        self.assertEqual((self.next()["enabled"], self.next()["routes"]), (False, []))

    def test_it_feeds_but_does_not_search_while_home_still_searches(self):
        self.minutes(6)
        self.minutes(15, carrier=False)
        self.assertTrue(self.backup.feeding)
        self.assertFalse(self.backup.searching())

    def test_without_a_copy_of_home_it_leaves_the_public_list_alone(self):
        self.scan("DEN", "LAS", ["F9 1"])
        self.carrier.round_trip()
        self.home_up = False
        self.minutes(20)
        self.assertFalse(self.backup.feeding)
        self.assertEqual(self.numbers(self.public), ["F9 1"])

    def test_without_the_referee_it_stands_down(self):
        self.minutes(6)
        self.home_up = False
        self.minutes(12)
        self.assertTrue(self.backup.searching())
        self.site_up = False
        self.minutes(1)
        self.assertFalse(self.backup.feeding or self.backup.searching())

    def test_two_backups_stand_in_line(self):
        second = self.standby("second")
        self.minutes(6, self.backup, second)
        self.home_up = False
        self.minutes(15, self.backup, second)
        self.assertEqual((self.backup.feeding, second.feeding), (True, False))
        self.minutes(12, second)                                      # the first has gone dark as well
        self.assertTrue(second.feeding)

    def test_the_newer_check_wins_and_junk_is_left_out(self):
        self.scan("DEN", "LAS", ["F9 1"])
        route = lambda number, at: {"origin": "DEN", "destination": "LAS", "date": self.DAY, "scanned_at": at,
                                    "flights": [flight("DEN", "LAS", self.DAY, number)]}
        for number, shift in (("F9 2", -60), ("F9 3", 600)):          # an older check, and a clock hours ahead
            self.home.take_handover({"routes": [route(number, iso(self.clock + timedelta(minutes=shift)))]})
            self.assertEqual(self.numbers(self.home), ["F9 1"])
        self.home.take_handover({"routes": [route("F9 4", iso(self.clock + timedelta(minutes=2)))]})
        self.assertEqual(self.numbers(self.home), ["F9 4"])
        for junk in (None, [], {"routes": "x", "attempts": [1, ["DEN"]], "known": [["DEN", "LAS", 5, None, "x"]],
                                "stats": [["DEN", "LAS", 1, 9, None]], "pause": "x", "limit_last": 7}):
            self.home.take_handover(junk)
        self.assertFalse(self.home.pause_state()["paused"])

    def test_nothing_private_is_handed_over(self):
        self.home.add_donation(16, name="Pat Donor")
        self.home.record_lookup("DEN", "some-device")
        text = json.dumps(self.home.handover())
        self.assertNotIn("Pat Donor", text)
        self.assertEqual(set(self.home.handover(everything=False)),
                         {"routes", "attempts", "known", "stats", "pause", "limit_last"})
        self.assertEqual(self.public.mirror_apply({}, place=1)["usage"], {})

    def test_a_pause_cleared_by_hand_stays_cleared(self):
        self.home._after_batch(0, 1, 0)
        old = self.home.handover(everything=False)
        self.later(1)
        self.home.resume()
        self.home.take_handover(old)
        self.assertFalse(self.home.pause_state()["paused"])


class StandbySetupTests(unittest.TestCase):
    def test_it_makes_its_own_key_once_and_prints_only_the_fingerprint(self):
        import contextlib
        import io
        import standby
        old, standby.SETUP_PATH = standby.SETUP_PATH, Path(_TMP) / "standby-setup.json"
        said = []
        try:
            for home in ("https://home.example/", "https://home2.example"):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(standby.setup("pi-1", home, "https://public.example"), 0)
                said.append(out.getvalue().strip())
            cfg = standby.load()
            self.assertEqual((cfg["name"], cfg["home"]), ("pi-1", "https://home2.example"))
            self.assertEqual(said, [config.key_fingerprint(cfg["key"])] * 2)                 # the key stayed the same
            self.assertNotIn(cfg["key"], "".join(said))
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(standby.setup("bad name", "https://a.example", "https://b.example"), 2)
                self.assertEqual(standby.setup("ok", "http://a.example", "https://b.example"), 2)
        finally:
            standby.SETUP_PATH = old


class VisitorTests(OfficeCase):
    """What someone with the app open gets to see."""

    def test_a_flight_that_has_left_is_not_shown(self):
        now, day = datetime.now(tz=timezone.utc), "2026-12-13"
        leaves = lambda minutes: (now + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
        flights = [{**flight("DEN", "LAS", day, number), "departure_utc": at} for number, at in (
            ("F9 1", leaves(-5)), ("F9 2", leaves(45)), ("F9 3", None), ("F9 4", "soon"))]
        self.office.record_results("pc", [{"origin": "DEN", "destination": "LAS", "date": day, "status": "ok",
                                           "flights": flights}], seconds=5)
        shown = {f["flight_number"] for f in self.office.cache.get_flights("DEN", day, max_age_minutes=600)}
        self.assertEqual(shown, {"F9 2", "F9 3", "F9 4"})             # gone, to come, and no usable time
        self.assertEqual(self.office.cache.scan_summary("DEN", day)["routes"], 1)      # it still counts as checked

    def test_it_knows_which_cities_have_flights_to_show(self):
        now, day = datetime.now(tz=timezone.utc), "2026-12-13"
        later, gone = ((now + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ") for h in (3, -1))
        for origin, dest, flights in (
                ("DEN", "LAS", [{"departure_utc": later}, {"departure_utc": later}]), ("ATL", "LAS", [{"departure_utc": gone}]),
                ("MCO", "LAX", [{"gowild_fare": 30.81, "departure_utc": later}]), ("LAS", "DEN", [])):
            self.office.record_results("pc", [{"origin": origin, "destination": dest, "date": day, "status": "ok", "flights": [
                {**flight(origin, dest, day, f"F9 {i}"), **extra} for i, extra in enumerate(flights)]}], seconds=5)
        self.assertEqual(self.office.cache.cities_with_flights([day], 600, 16), {"DEN": {day: 2}})
        self.assertEqual(self.office.cache.cities_with_flights([day], 600)["MCO"], {day: 1})       # with no fare cap
        self.assertEqual(self.office.cache.cities_with_flights(["2026-12-20"], 600), {})

    def test_nothing_reloads_the_page_under_a_new_visitor(self):
        static = Path(config.APP_DIR) / "static"
        worker = (static / "sw.js").read_text("utf-8")
        self.assertNotIn(".navigate(", worker)
        self.assertLess(worker.index("NO_SIGNAL_PAGE = "), worker.index("new Response(NO_SIGNAL_PAGE"))
        page = (static / "index.html").read_text("utf-8")
        self.assertEqual(page.count("location.reload("), 1)           # only where an old copy was in charge
        self.assertLess(page.index("serviceWorker.controller) return"), page.index("location.reload("))


class PublicPagesTests(unittest.TestCase):
    """The addresses anyone can type."""

    @classmethod
    def setUpClass(cls):
        from fastapi.testclient import TestClient
        import server
        cls.server, cls.client = server, TestClient(server.app)

    def test_there_is_no_public_list_of_addresses(self):
        for path in ("/docs", "/redoc", "/openapi.json"):
            self.assertEqual(self.client.get(path).status_code, 404, path)

    def test_a_mistyped_page_leads_back_to_the_app(self):
        page = self.client.get("/flights", headers={"accept": "text/html"})
        self.assertEqual(page.status_code, 404)
        self.assertIn('href="/"', page.text)
        self.assertEqual(self.client.get("/api/nope", headers={"accept": "text/html"}).json(), {"detail": "Not Found"})

    def test_a_private_page_looks_like_one_that_is_not_there(self):
        self.server.MIRROR = True
        try:
            for accept in ("text/html", "application/json"):
                hidden, lost = (self.client.get(path, headers={"accept": accept}) for path in ("/admin", "/nothing-here"))
                self.assertEqual((hidden.status_code, hidden.text), (lost.status_code, lost.text))
        finally:
            self.server.MIRROR = False

    def test_link_previews_and_uptime_checks_get_an_answer(self):
        for path in ("/", "/landing", "/health", "/favicon.ico"):
            self.assertEqual(self.client.head(path).status_code, 200, path)
            self.assertEqual(self.client.get(path).status_code, 200, path)


class StandbyDoorTests(unittest.TestCase):
    """The one private path a customer-site device may reach, and only with a backup's key."""

    def test_only_the_backups_key_opens_it_and_it_opens_nothing_else(self):
        from fastapi.testclient import TestClient
        import server
        key, path = "d" * 43, Path(_TMP) / "standby-door.sha256"
        path.write_text(f"door {config.key_fingerprint(key)}\n", "utf-8")
        old, config.STANDBY_KEYS_PATH, server.PRIVATE_MODE = config.STANDBY_KEYS_PATH, path, "tailscale"
        try:
            c, device = TestClient(server.app), {"x-forwarded-for": "100.64.0.9"}      # no person behind it
            go = lambda where, headers: c.post(where, json={}, headers={**device, **headers}).status_code
            self.assertEqual(go("/api/worker/standby", {"X-Standby-Key": key}), 200)
            self.assertEqual(go("/api/worker/standby", {"X-Standby-Key": "e" * 43}), 401)
            self.assertEqual(go("/api/worker/standby", {"X-Standby-Key": key, "tailscale-funnel-request": "1"}), 404)
            self.assertEqual(go("/api/worker/next", {"X-Worker-Key": key}), 404)
            self.assertEqual(c.get("/admin", headers=device).status_code, 404)
            person = {"tailscale-user-login": "owner@example.com"}
            self.assertEqual(go("/api/worker/next", {**person, "X-Worker-Key": key}), 401)
        finally:
            config.STANDBY_KEYS_PATH, server.PRIVATE_MODE = old, ""


class PublicCopyHttpTests(unittest.TestCase):
    """The same server, started as a public copy: flights and the app, nothing else."""

    KEY = "k" * 43

    @classmethod
    def setUpClass(cls):
        from fastapi.testclient import TestClient
        import server
        cls.server = server
        cls.client = TestClient(server.app)

    def setUp(self):
        self.server.MIRROR = self.server.office.mirror = True
        os.environ["GOWILD_MIRROR_KEY_SHA256"] = config.key_fingerprint(self.KEY)

    def tearDown(self):
        self.server.MIRROR = self.server.office.mirror = False
        self.server.office._utc_offset = None
        os.environ.pop("GOWILD_MIRROR_KEY_SHA256", None)

    def test_it_has_no_back_office_and_takes_no_scanners(self):
        c, worker = self.client, {"X-Worker-Key": config.worker_key()}
        for path in ("/admin", "/api/admin/session", "/api/admin/state", "/static/admin.js",
                     "/static/admin.html", "/api/worker/status"):
            self.assertEqual(c.get(path, headers=worker).status_code, 404, path)
        for path in ("/api/worker/next", "/api/worker/report", "/api/worker/submit",
                     "/api/worker/export", "/api/worker/usage", "/api/admin/login", "/api/admin/setup"):
            self.assertEqual(c.post(path, json={}, headers=worker).status_code, 404, path)

    def test_the_app_still_works(self):
        c = self.client
        for path in ("/", "/landing", "/api/config", "/api/cities", "/api/scan-all?origin=DEN&auto=1",
                     "/static/manifest.json"):
            self.assertEqual(c.get(path).status_code, 200, path)
        self.assertEqual(c.post("/api/event", json={"kind": "prompt_shown"}).status_code, 204)
        health = c.get("/health").json()
        self.assertEqual(health["status"], "ok")
        self.assertIn("synced_at", health["public_copy"])

    def test_only_the_carrier_can_hand_it_a_flight_list(self):
        c = self.client
        self.assertEqual(c.post("/api/mirror/sync", json={}).status_code, 401)
        for wrong in ("x" * 43, "short", config.worker_key(), config.key_fingerprint(self.KEY)):
            reply = c.post("/api/mirror/sync", json={}, headers={"X-Mirror-Key": wrong})
            self.assertEqual(reply.status_code, 401, wrong[:6])
        os.environ["GOWILD_MIRROR_KEY_SHA256"] = "not a fingerprint"
        self.assertEqual(c.post("/api/mirror/sync", json={}, headers={"X-Mirror-Key": self.KEY}).status_code, 401)

    def test_what_the_carrier_hands_over_is_what_the_app_gets(self):
        c, key = self.client, {"X-Mirror-Key": self.KEY}
        day = self.server.office.day(1)
        at = datetime.now(tz=timezone.utc).isoformat()
        state = c.post("/api/mirror/sync", json={}, headers=key).json()
        self.assertFalse(state["applied"])
        self.assertTrue(state["epoch"])

        def lookups(state):
            return sum(sum(d["lookups"].values()) for d in state["usage"].values())
        before = lookups(state)
        reply = c.post("/api/mirror/sync", headers=key, json={
            "dataset": "home-1", "after": 0, "cursor": 12, "reset": True, "more": False,
            "routes": [{"origin": "DEN", "destination": "LAS", "date": day, "scanned_at": at,
                        "flights": [dict(flight("DEN", "LAS", day, "F9 77"), scanned_at=at)]}],
        }).json()
        self.assertEqual((reply["applied"], reply["cursor"], reply["dataset"]), (True, 12, "home-1"))
        data = c.get(f"/api/scan-all?origin=DEN&date={day}", headers={"X-GW-Device": "device-zzzzzzzz"}).json()
        self.assertEqual([f["flight_number"] for f in data["flights"]], ["F9 77"])
        self.assertEqual(data["checked"]["newest"], at)
        self.assertEqual(c.get("/health").json()["public_copy"]["routes"], 1)
        state = c.post("/api/mirror/sync", json={}, headers=key).json()   # the lookup above is reported
        self.assertEqual(lookups(state), before + 1)
        self.assertIn("DEN", state["looking"])

    def test_a_private_server_is_not_fed_this_way_but_serves_the_carrier(self):
        self.server.MIRROR = self.server.office.mirror = False
        c, worker = self.client, {"X-Worker-Key": config.worker_key()}
        self.assertEqual(c.post("/api/mirror/sync", json={}, headers={"X-Mirror-Key": self.KEY}).status_code, 404)
        self.assertEqual(c.post("/api/worker/export", json={}).status_code, 401)
        export = c.post("/api/worker/export", json={"after": 0}, headers=worker).json()
        self.assertTrue(export["reset"] and export["dataset"])
        self.assertEqual(set(export["settings"]),
                         {"max_age_minutes", "max_fare", "donate_url", "donate_amount", "donate_prompt"})
        self.assertIn("utc_offset", export["clock"])
        self.assertEqual(c.post("/api/worker/usage", json={"source": "copy-1", "usage": {}}, headers=worker).json()["status"], "ok")
        self.assertEqual(c.post("/api/worker/usage", json={"source": "", "usage": {}}, headers=worker).status_code, 400)
        self.assertNotIn("public_copy", c.get("/health").json())


class CarrierSetupTests(unittest.TestCase):
    """Choosing a public copy on the scanning PC: the key stays here, only its fingerprint goes out."""

    def setUp(self):
        name = self.id().split(".")[-1]
        self.saved = (config.REMOTE_PATH, config.MIRROR_KEY_HASH_PATH)
        config.REMOTE_PATH = Path(_TMP) / f"remote-{name}.json"
        config.MIRROR_KEY_HASH_PATH = Path(_TMP) / f"mirror-{name}" / "relay-key.sha256"

    def tearDown(self):
        config.REMOTE_PATH, config.MIRROR_KEY_HASH_PATH = self.saved

    def run_setup(self, *args):
        import contextlib
        import io
        import mirror_relay
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = mirror_relay.main(list(args))
        return code, out.getvalue()

    def test_setup_makes_a_key_and_publishes_only_its_fingerprint(self):
        self.assertIsNone(config.mirror_target())
        self.assertFalse(config.mirror_key_ok("k" * 43))             # nothing to compare with yet
        code, said = self.run_setup("--setup", "https://public.example.com/")
        self.assertEqual(code, 0)
        target = config.mirror_target()
        self.assertEqual(target["url"], "https://public.example.com")
        self.assertGreaterEqual(len(target["key"]), 43)
        self.assertNotIn(target["key"], said)
        published = config.MIRROR_KEY_HASH_PATH.read_text("utf-8")
        self.assertNotIn(target["key"], published)
        self.assertEqual(config.mirror_key_hash(), config.key_fingerprint(target["key"]))
        self.assertTrue(config.mirror_key_ok(target["key"]))
        self.assertFalse(config.mirror_key_ok(target["key"][:-1] + "!"))
        self.run_setup("--setup", "https://other.example.com")       # the key is kept
        self.assertEqual(config.mirror_target(), {"url": "https://other.example.com", "key": target["key"]})
        code, said = self.run_setup("--new-key")
        self.assertNotEqual(config.mirror_target()["key"], target["key"])
        self.assertFalse(config.mirror_key_ok(target["key"]))
        self.assertTrue(config.mirror_key_ok(config.mirror_target()["key"]))

    def test_setup_turns_down_an_address_that_is_not_https(self):
        code, _ = self.run_setup("--setup", "http://public.example.com")
        self.assertEqual(code, 2)
        self.assertIsNone(config.mirror_target())
        self.assertFalse(config.MIRROR_KEY_HASH_PATH.exists())

    def test_a_short_key_is_never_accepted_even_if_its_fingerprint_matches(self):
        os.environ["GOWILD_MIRROR_KEY_SHA256"] = config.key_fingerprint("hunter2")
        try:
            self.assertFalse(config.mirror_key_ok("hunter2"))
        finally:
            os.environ.pop("GOWILD_MIRROR_KEY_SHA256", None)

    def test_the_launcher_runs_the_carrier_next_to_the_scanner(self):
        import run_local
        config.save_remote("https://pi.example.ts.net/", "key-123")
        config.save_mirror("https://public.example.com/", "m" * 43)
        self.assertEqual(config.remote(), {"server": "https://pi.example.ts.net", "worker_key": "key-123"})
        children, what = run_local.planned_children("python", {})
        self.assertEqual([name for name, _args, _env in children], ["scanner", "relay"])
        self.assertEqual(children[1][1], ["python", "mirror_relay.py"])
        self.assertEqual(children[1][2]["GOWILD_SERVER"], "https://pi.example.ts.net")
        self.assertIn("https://public.example.com", what)
        self.assertNotIn("m" * 43, what)
        config.save_remote("https://pi.example.ts.net/", "key-456")  # saving one keeps the other
        self.assertEqual(config.mirror_target()["url"], "https://public.example.com")

    def test_the_carrier_explains_what_is_wrong_in_plain_words(self):
        import urllib.error
        import mirror_relay

        def refuse(code):
            def send(url, payload, headers, timeout):
                raise urllib.error.HTTPError(url, code, "x", None, None)
            return send

        for code, words in ((404, "not running the public-copy version"), (401, "refused this PC's key")):
            carrier = mirror_relay.Carrier("https://home.example", "w", "https://public.example", "m" * 43,
                                           send=refuse(code))
            with self.assertRaises(mirror_relay.CarrierError) as caught:
                carrier.round_trip()
            self.assertIn(words, str(caught.exception))
            self.assertIsNone(carrier.state)

        def offline(url, payload, headers, timeout):
            raise urllib.error.URLError("no route to host")
        carrier = mirror_relay.Carrier("https://home.example", "w", "https://public.example", "m" * 43, send=offline)
        with self.assertRaises(mirror_relay.CarrierError) as caught:
            carrier.round_trip()
        self.assertIn("Could not reach the public site", str(caught.exception))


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

    def test_it_can_say_what_the_page_showed_of_nonstop_flying(self):
        trips = [(0, "Nonstop", 15.41), (0, "Nonstop", -1), (1, "1 Stop PHX", 25.21), (1, "1 Stop SLC", -1),
                 (2, "2 Stops", -1)]
        data = {"journeys": [{"departureStation": "DEN", "arrivalStation": "LAS", "departureDate": "2026-12-14T00:00:00",
                              "flights": [{"isGoWildFareEnabled": fare > 0, "goWildFare": fare, "stopCount": stops,
                                           "stopsText": text, "legs": [{"flightNumber": 2000 + i}]}
                                          for i, (stops, text, fare) in enumerate(trips)]}]}
        seen = {}
        page = FakePage(data=json.dumps(data).replace('"', "&quot;"))
        status, flights, listed = asyncio.run(
            actions_scanner.scan_route_detailed(page, "DEN", "LAS", "2026-12-14", seen))
        self.assertEqual((status, len(flights), listed), ("ok", 2, 5))
        self.assertEqual((seen["nonstop"], seen["legs"]),
                         (2, [["DEN", "LAS"], ["DEN", "PHX"], ["DEN", "SLC"], ["PHX", "LAS"], ["SLC", "LAS"]]))
        # every nonstop flight is passed on, with its GoWild fare only when a seat is on sale
        self.assertEqual([(f["flight_number"], f["gowild_fare"], f["date"]) for f in seen["direct"]],
                         [("F9 2000", 15.41, "2026-12-14"), ("F9 2001", None, "2026-12-14")])
        nothing = {}
        blocked = FakePage(lands_on="https://booking.flyfrontier.com/Flight/Redirect")
        asyncio.run(actions_scanner.scan_route_detailed(blocked, "DEN", "LAS", "2026-12-14", nothing))
        self.assertEqual(nothing, {})                      # a search that did not work says nothing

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
        self.assertNotIn("nonstop", results[0])

    def test_each_result_says_what_was_seen_of_nonstop_flying(self):
        (result,) = self.run_batch([FakePage(data=flight_data(15.41, -1))], self.routes(1))
        self.assertEqual((result["status"], result["listed"], result["nonstop"]), ("ok", 2, 2))
        self.assertEqual(result["legs"], [["DEN", "LAS"]])


if __name__ == "__main__":
    unittest.main(verbosity=2)
