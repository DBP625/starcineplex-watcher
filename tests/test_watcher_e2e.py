"""End-to-end orchestration tests for watcher.py."""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from unittest.mock import MagicMock

from src.api_client import CineplexAPIError, SeatMapAuthRequiredError, normalise_seats
from src.config_loader import (
    AlertsConfig,
    AppConfig,
    EndpointsConfig,
    MovieConfig,
    PlaywrightConfig,
    SeatsConfig,
    WatchConfig,
)
from src.models import MovieListing, SeatPlan, Showtime
from src.notifier import AlertDispatcher
from tests.fixtures import make_hall_payload
from watcher import HybridCineplexSource, WatcherEngine


class MutableFakeSource:
    """Controllable data source simulating multi-cycle release night events."""

    def __init__(self) -> None:
        self.movie_list: list[MovieListing] = []
        self.shows_by_date: dict[str, list[Showtime]] = {}
        self.plans: dict[str, SeatPlan] = {}
        self.seat_auth_required = False

    def movies(self) -> list[MovieListing]:
        return list(self.movie_list)

    def showtimes(self, cinema_id: str, date: str, movie_id: Optional[str] = None) -> list[Showtime]:
        return list(self.shows_by_date.get(date, []))

    def seat_plan(self, show_id: str, cinema_id: str = "", date: str = "") -> SeatPlan:
        if self.seat_auth_required:
            raise SeatMapAuthRequiredError("Login required")
        return self.plans.get(show_id, SeatPlan(show_id=show_id, seats=()))

    def close(self) -> None:
        pass


class TestWatcherEndToEnd(unittest.TestCase):
    def _make_config(self, state_file: Path, seat_map_public: bool = True) -> AppConfig:
        return AppConfig(
            movie=MovieConfig(title_match=["doomsday", "avengers"], exclude_match=["trailer"]),
            watch=WatchConfig(
                cinema_id="chattogram",
                cinema_name="Star Cineplex Chattogram",
                cinema_match=["chattogram"],
                dates=["2026-12-18"],
                wildcard_first_available=True,
                poll_seconds=60,
                request_delay_seconds=0.0,
                keep_watching_after_drop=True,
                watch_until=datetime.now(timezone.utc) + timedelta(days=5),
                state_file=str(state_file),
            ),
            seats=SeatsConfig(group_size=3, preference="back", avoid_last_row=True, alert_if_better_by=6.0),
            alerts=AlertsConfig(telegram=False, ntfy_topic="test-topic", max_escalations=1),
            endpoints=EndpointsConfig(seat_map_public=seat_map_public),
            playwright=PlaywrightConfig(enabled=True),
        )

    def test_full_release_lifecycle_drop_noop_new_showtime_seat_improved_and_wildcard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_config(Path(tmp) / "state.json")
            src = MutableFakeSource()
            dispatcher = AlertDispatcher(cfg.alerts, dry_run=True)
            engine = WatcherEngine(cfg, src, dispatcher)

            # Cycle 0: Nothing bookable yet
            self.assertEqual(engine.run_once(), [])

            # Cycle 1: Wildcard date 2026-12-17 preview drops AND 2026-12-18 drops with mediocre front/side seats
            src.movie_list = [
                MovieListing(title="Avengers: Doomsday", movie_id="m1", available_dates=("2026-12-17", "2026-12-18"))
            ]
            src.shows_by_date["2026-12-17"] = [
                Showtime("s_preview", "Avengers: Doomsday", "chattogram", "2026-12-17", "11:55 PM", "Hall 1")
            ]
            src.shows_by_date["2026-12-18"] = [
                Showtime("s1", "Avengers: Doomsday", "chattogram", "2026-12-18", "7:30 PM", "Hall 2")
            ]
            # Only front-left seats open initially on Dec 18 (low score)
            all_seats = {f"{r}{c}" for r in ("A", "B", "C", "D", "E", "F", "G", "H", "I") for c in range(1, 19)}
            src.plans["s1"] = normalise_seats(make_hall_payload(booked=all_seats - {"C1", "C2", "C3"}), show_id="s1")
            src.plans["s_preview"] = normalise_seats(make_hall_payload(booked=all_seats - {"H8", "H9", "H10"}), show_id="s_preview")

            events1 = engine.run_once()
            self.assertEqual(len(events1), 2)
            self.assertEqual({e.date for e in events1}, {"2026-12-17", "2026-12-18"})
            self.assertTrue(all(e.event_type == "DROP" for e in events1))

            # Cycle 2: No change -> zero alerts
            self.assertEqual(engine.run_once(), [])

            # Cycle 3: Second-wave showtime added on 2026-12-18
            src.shows_by_date["2026-12-18"].append(
                Showtime("s2", "Avengers: Doomsday", "chattogram", "2026-12-18", "10:30 PM", "Hall 3")
            )
            src.plans["s2"] = normalise_seats(make_hall_payload(booked=all_seats - {"E2", "E3", "E4"}), show_id="s2")
            events3 = engine.run_once()
            self.assertEqual(len(events3), 1)
            self.assertEqual(events3[0].event_type, "NEW_SHOWTIME")
            self.assertEqual(events3[0].showtimes[0].show_id, "s2")

            # Cycle 4: Cancellation opens prime deep back center seats (H9, H10, H11) on s1 -> SEAT_IMPROVED
            src.plans["s1"] = normalise_seats(make_hall_payload(booked=all_seats - {"H9", "H10", "H11"}), show_id="s1")
            events4 = engine.run_once()
            self.assertEqual(len(events4), 1)
            self.assertEqual(events4[0].event_type, "SEAT_IMPROVED")
            self.assertIsNotNone(events4[0].recommendation)
            assert events4[0].recommendation is not None
            self.assertEqual(events4[0].recommendation.best.seat_ids, ["H9", "H10", "H11"])
            self.assertIsNotNone(events4[0].previous_best_score)

            # Cycle 5: Same prime seats remain -> no duplicate alert
            self.assertEqual(engine.run_once(), [])
            dispatcher.close()

    def test_private_seat_map_still_fires_drop_alert(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_config(Path(tmp) / "state.json", seat_map_public=True)
            src = MutableFakeSource()
            src.seat_auth_required = True
            src.shows_by_date["2026-12-18"] = [
                Showtime("s1", "Avengers: Doomsday", "chattogram", "2026-12-18", "7:30 PM", "Hall 2")
            ]
            dispatcher = AlertDispatcher(cfg.alerts, dry_run=True)
            engine = WatcherEngine(cfg, src, dispatcher)
            events = engine.run_once()
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].event_type, "DROP")
            self.assertEqual(events[0].seat_map_status, "private")
            self.assertIsNone(events[0].recommendation)
            dispatcher.close()

    def test_hybrid_source_falls_back_to_playwright_when_json_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_config(Path(tmp) / "state.json")
            cfg.endpoints.showtimes = "https://ticket.cineplexbd.com/api/shows?date={date}"

            mock_api = MagicMock()
            mock_api.showtimes.side_effect = CineplexAPIError("502 Bad Gateway")
            mock_pw = MagicMock()
            expected = [Showtime("pw_1", "Avengers: Doomsday", "chattogram", "2026-12-18", "7:30 PM", "Hall 2")]
            mock_pw.showtimes.return_value = expected

            hybrid = HybridCineplexSource(cfg, api_client=mock_api, pw_client=mock_pw)
            got = hybrid.showtimes("chattogram", "2026-12-18")
            self.assertEqual(got, expected)
            mock_api.showtimes.assert_called_once()
            mock_pw.showtimes.assert_called_once()

    def test_watch_until_cutoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = self._make_config(Path(tmp) / "state.json")
            cfg.watch.watch_until = datetime(2026, 12, 20, 23, 59, tzinfo=timezone(timedelta(hours=6)))
            engine = WatcherEngine(cfg, MutableFakeSource(), AlertDispatcher(cfg.alerts, dry_run=True))
            self.assertFalse(engine.is_past_watch_until(datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)))
            self.assertTrue(engine.is_past_watch_until(datetime(2026, 12, 21, 0, 0, tzinfo=timezone.utc)))


if __name__ == "__main__":
    unittest.main()
