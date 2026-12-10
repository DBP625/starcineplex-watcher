"""Tests for the starcineplex.com (api.kichole.com) data source and watcher robustness."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any, Optional
from unittest.mock import MagicMock

from src.api_client import CineplexAPIError
from src.config_loader import (
    AlertsConfig,
    AppConfig,
    EndpointsConfig,
    MovieConfig,
    PlaywrightConfig,
    SeatsConfig,
    WatchConfig,
)
from src.differ import load as load_state
from src.kichole_client import KicholeCineplexClient, _format_time, normalise_availability
from src.models import Showtime
from src.seat_scorer import recommend_seats
from watcher import HealthMonitor, WatcherEngine, _sibling_state_file

API = "https://api.kichole.com"
VENUE = "venue-bali"
OTHER_VENUE = "venue-dhaka"
DOOMSDAY = "mv-doomsday"
ENCORE = "mv-encore"

CATALOG = [
    {"id": DOOMSDAY, "title": {"en": "Avengers: Doomsday", "bn": "x"}, "isUpcoming": True},
    {"id": ENCORE, "title": {"en": "Avengers Endgame: Encore"}, "isUpcoming": False},
]


def _show(sid: str, movie: str, date: str, time: str = "19:30", venue: str = VENUE, status: str = "Selling") -> dict:
    return {
        "id": sid,
        "movieId": movie,
        "venueId": venue,
        "seatMapId": "map-1",
        "date": date,
        "time": time,
        "status": status,
        "availableSeats": 100,
    }


def make_availability(sold: set[str] = frozenset(), reverse_rows: bool = True) -> dict:
    """Bali-Arcade-like hall: rows A..E, labels 1..9 printed right-to-left (label n -> column 10-n)."""
    rows = ["A", "B", "C", "D", "E"]
    seats = []
    for r in rows:
        for n in range(1, 10):
            label = f"{r}{n}"
            seats.append(
                {
                    "label": label,
                    "row": r,
                    "column": 10 - n,
                    "status": "Sold" if label in sold else "Available",
                    "onlineLocked": False,
                    "onlineHold": False,
                }
            )
    stored = list(reversed(rows)) if reverse_rows else rows
    return {
        "showId": "s1",
        "seats": seats,
        "orientation": {"reverseRowOrder": reverse_rows, "reverseColumnOrder": True},
        "sectionBands": [{"name": "Premium", "rows": stored}],
    }


class FakeHttp:
    """Stands in for CineplexAPI: routes URLs to canned payloads."""

    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes = routes
        self.calls: list[str] = []
        self.s = MagicMock()
        self.s.headers = {}

    def get_json(self, url: str, allow_auth_error: bool = False) -> Any:
        self.calls.append(url)
        path = url[len(API) + 1 :]
        if path not in self.routes:
            raise CineplexAPIError(f"unrouted {path}")
        val = self.routes[path]
        if isinstance(val, Exception):
            raise val
        return val

    def close(self) -> None:
        pass


def make_client(routes: dict[str, Any], title_match: Optional[list[str]] = None) -> KicholeCineplexClient:
    ep = EndpointsConfig(kichole_venue_id=VENUE)
    movie = MovieConfig(title_match=title_match or ["doomsday"])
    return KicholeCineplexClient(ep, movie, cinema_id="chattogram", http=FakeHttp(routes))  # type: ignore[arg-type]


class TestKicholeClient(unittest.TestCase):
    def test_showtimes_filters_dead_and_foreign_shows_and_builds_deep_link(self) -> None:
        routes = {
            "catalog/api/movies?listing=active&orgId=0ab00001-0000-0000-0000-000000000001": CATALOG,
            f"inventory/api/shows?venueId={VENUE}&date=2026-12-16": [
                _show("s2", DOOMSDAY, "2026-12-16", "22:30"),
                _show("s1", DOOMSDAY, "2026-12-16", "19:30"),
                _show("dead", DOOMSDAY, "2026-12-16", status="Cancelled"),
                _show("foreign", DOOMSDAY, "2026-12-16", venue=OTHER_VENUE),
            ],
            "inventory/api/seat-maps/map-1": {"name": "Hall 2 Seat Map"},
        }
        shows = make_client(routes).showtimes("chattogram", "2026-12-16")
        self.assertEqual([s.show_id for s in shows], ["s1", "s2"])
        self.assertEqual(shows[0].title, "Avengers: Doomsday")
        self.assertEqual(shows[0].time, "7:30 PM")
        self.assertEqual(shows[0].hall, "Hall 2")
        self.assertEqual(shows[0].booking_url, "https://starcineplex.com/shows/s1/seats")

    def test_movies_wildcard_dates_only_for_our_venue(self) -> None:
        routes = {
            "catalog/api/movies?listing=active&orgId=0ab00001-0000-0000-0000-000000000001": CATALOG,
            # API ignores venueId with movieId, so foreign + cancelled + past rows come back too.
            f"inventory/api/shows?movieId={DOOMSDAY}": [
                _show("a", DOOMSDAY, "2099-12-17"),
                _show("b", DOOMSDAY, "2099-12-20", venue=OTHER_VENUE),
                _show("c", DOOMSDAY, "2099-12-21", status="Cancelled"),
                _show("d", DOOMSDAY, "2000-01-01"),
            ],
        }
        client = make_client(routes)
        movies = {m.movie_id: m for m in client.movies()}
        self.assertEqual(movies[DOOMSDAY].available_dates, ("2099-12-17",))
        self.assertEqual(movies[ENCORE].available_dates, ())
        # Non-matching movies must not cost an extra request each.
        self.assertFalse(any(ENCORE in c for c in client.http.calls))  # type: ignore[attr-defined]

    def test_availability_uses_physical_columns_and_screen_first_rows(self) -> None:
        plan = normalise_availability(make_availability(sold={"D5"}))
        self.assertEqual(plan.row_order, ("A", "B", "C", "D", "E"))
        d4 = next(s for s in plan.seats if s.seat_id == "D4")
        self.assertEqual(d4.col, 6)
        self.assertFalse(next(s for s in plan.seats if s.seat_id == "D5").available)

    def test_availability_without_reverse_keeps_stored_order(self) -> None:
        plan = normalise_availability(make_availability(reverse_rows=False))
        self.assertEqual(plan.row_order, ("A", "B", "C", "D", "E"))

    def test_locked_or_held_seats_are_unavailable(self) -> None:
        data = make_availability()
        data["seats"][0]["onlineLocked"] = True
        data["seats"][1]["onlineHold"] = True
        plan = normalise_availability(data)
        self.assertEqual(len(plan.available_seats), len(plan.seats) - 2)

    def test_recommendation_on_real_shape_prefers_deep_back_centre(self) -> None:
        plan = normalise_availability(make_availability(sold={"D5"}))
        rec = recommend_seats(plan, SeatsConfig())
        assert rec is not None
        # E is the back wall (avoided); D5 sold breaks D's centre, so best centre block is D or C.
        self.assertIn(rec.best.row, ("C", "D"))
        self.assertNotIn("D5", rec.best.seat_ids)
        # Label prints ascending even though columns run right-to-left.
        nums = [int(x[1:]) for x in rec.best.label.split(", ")]
        self.assertEqual(nums, sorted(nums))

    def test_format_time(self) -> None:
        self.assertEqual(_format_time("09:05"), "9:05 AM")
        self.assertEqual(_format_time("22:30"), "10:30 PM")
        self.assertEqual(_format_time("weird"), "weird")


class FlakySource:
    def __init__(self) -> None:
        self.fail = False
        self.shows = [Showtime(show_id="s1", title="Avengers: Doomsday", cinema_id="chattogram", date="2026-12-18")]

    def movies(self) -> list:
        return []

    def showtimes(self, cinema_id: str, date: str, movie_id: Optional[str] = None) -> list[Showtime]:
        if self.fail:
            raise CineplexAPIError("network down")
        return list(self.shows)

    def seat_plan(self, show_id: str, cinema_id: str = "", date: str = ""):
        raise CineplexAPIError("no seats in this test")

    def close(self) -> None:
        pass


def _cfg(state_file: Path, health_after: int = 2) -> AppConfig:
    return AppConfig(
        movie=MovieConfig(title_match=["doomsday"]),
        watch=WatchConfig(
            cinema_id="chattogram",
            cinema_name="Star Cineplex Chattogram",
            cinema_match=["chattogram"],
            dates=["2026-12-18"],
            wildcard_first_available=False,
            state_file=str(state_file),
            health_alert_after_failures=health_after,
        ),
        seats=SeatsConfig(),
        alerts=AlertsConfig(telegram=False),
        endpoints=EndpointsConfig(seat_map_public=False),
        playwright=PlaywrightConfig(enabled=False),
    )


class TestWatcherRobustness(unittest.TestCase):
    def test_fetch_failure_does_not_wipe_snapshot_or_redrop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(Path(tmp) / "state.json")
            src = FlakySource()
            dispatcher = MagicMock()
            dispatcher.dispatch.return_value = {"dry_run": True}
            engine = WatcherEngine(cfg, src, dispatcher)

            self.assertEqual([e.event_type for e in engine.run_once()], ["DROP"])
            self.assertTrue(engine.last_cycle_ok)

            src.fail = True
            self.assertEqual(engine.run_once(), [])
            self.assertFalse(engine.last_cycle_ok)
            self.assertEqual(load_state(cfg.watch.state_file)["snapshots"]["doomsday|chattogram|2026-12-18"], ["s1"])

            src.fail = False
            self.assertEqual(engine.run_once(), [], "recovery must not re-fire DROP")
            self.assertTrue(engine.last_cycle_ok)

    def test_health_monitor_alerts_once_then_recovers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dispatcher = MagicMock()
            hm = HealthMonitor(_cfg(Path(tmp) / "s.json", health_after=2), dispatcher)
            hm.record(False, "boom")
            self.assertEqual(dispatcher.send_health_alert.call_count, 0)
            hm.record(False, "boom")
            hm.record(False, "boom")
            self.assertEqual(dispatcher.send_health_alert.call_count, 1)
            hm.record(True)
            self.assertEqual(dispatcher.send_health_alert.call_count, 2)
            self.assertIn("recovered", dispatcher.send_health_alert.call_args[0][0])

    def test_sibling_state_file(self) -> None:
        self.assertEqual(_sibling_state_file("state.json", "mock"), "state.mock.json")
        self.assertEqual(_sibling_state_file("logs/state.json", "dryrun"), "logs/state.dryrun.json")
        self.assertEqual(_sibling_state_file("state", "mock"), "state.mock")


if __name__ == "__main__":
    unittest.main()
