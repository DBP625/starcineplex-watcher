"""Unit tests for src/api_client.py."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from src.api_client import (
    CineplexAPI,
    SeatMapAuthRequiredError,
    matches_movie,
    normalise_available_seats,
    normalise_movies,
    normalise_seats,
    normalise_shows,
)
from src.config_loader import EndpointsConfig, MovieConfig
from tests.fixtures import SAMPLE_MOVIES_PAYLOAD, SAMPLE_SHOWTIMES_DEC18, make_hall_payload


class TestApiClientNormalization(unittest.TestCase):
    def test_normalise_movies_extracts_dates_and_status(self) -> None:
        movies = normalise_movies(SAMPLE_MOVIES_PAYLOAD)
        self.assertEqual(len(movies), 3)
        self.assertEqual(movies[0].title, "Avengers: Doomsday")
        self.assertEqual(movies[0].movie_id, "mv_doomsday_2026")
        self.assertEqual(movies[0].available_dates, ("2026-12-17", "2026-12-18"))
        self.assertFalse(movies[0].is_coming_soon)
        self.assertTrue(movies[1].is_coming_soon)

    def test_matches_movie_rejects_trailer_banners(self) -> None:
        cfg = MovieConfig(title_match=["doomsday", "avengers"], exclude_match=["trailer", "coming soon"])
        self.assertTrue(matches_movie("Avengers: Doomsday (3D)", cfg))
        self.assertFalse(matches_movie("Avengers: Doomsday Trailer Launch", cfg))
        self.assertFalse(matches_movie("Dune: Messiah", cfg))

    def test_matches_movie_by_site_id(self) -> None:
        cfg = MovieConfig(title_match=["doomsday"], site_movie_id="mv_999")
        self.assertTrue(matches_movie("Untitled Event", cfg, movie_id="mv_999"))

    def test_normalise_shows_flattens_nested_structure(self) -> None:
        shows = normalise_shows(SAMPLE_SHOWTIMES_DEC18, cinema_id="chattogram", default_date="2026-12-18")
        self.assertEqual(len(shows), 4)
        ids = {s.show_id for s in shows}
        self.assertIn("ctg_18_1930", ids)
        hall2 = next(s for s in shows if s.show_id == "ctg_18_1930")
        self.assertEqual(hall2.hall, "Hall 2")
        self.assertEqual(hall2.time, "7:30 PM")
        self.assertEqual(hall2.date, "2026-12-18")

    def test_normalise_seats_row_grouped_and_flat_and_spacers(self) -> None:
        grouped = make_hall_payload(rows=("G", "H"), cols=4, booked={"H2"})
        plan = normalise_seats(grouped, show_id="s1")
        self.assertEqual(plan.row_order, ("G", "H"))
        self.assertEqual(plan.min_col, 1)
        self.assertEqual(plan.max_col, 4)
        self.assertEqual(len(plan.seats), 8)
        self.assertEqual(len(plan.available_seats), 7)

        # Flat format with aisle spacer and boolean isBooked
        flat_payload = {
            "seats": [
                {"label": "H1", "isBooked": False},
                {"label": "H2", "type": "aisle"},
                {"label": "H3", "isBooked": True},
                {"label": "H4", "isBooked": False},
            ]
        }
        flat_plan = normalise_seats(flat_payload, show_id="s2")
        self.assertEqual([s.seat_id for s in flat_plan.available_seats], ["H1", "H4"])

        # Spec §6 helper format
        avail_dicts = normalise_available_seats(flat_payload)
        self.assertEqual(avail_dicts, [{"row": "H", "col": 1, "id": "H1"}, {"row": "H", "col": 4, "id": "H4"}])

    def test_seat_plan_401_raises_auth_required(self) -> None:
        mock_session = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status_code = 401
        mock_session.request.return_value = mock_resp

        ep = EndpointsConfig(
            seatplan="https://ticket.cineplexbd.com/api/seat-plan?showId={show_id}",
            seat_map_public=True,
        )
        api = CineplexAPI(endpoints=ep, request_delay_seconds=0.0, max_retries=0, session=mock_session)
        with self.assertRaises(SeatMapAuthRequiredError):
            api.seat_plan("ctg_18_1930")


if __name__ == "__main__":
    unittest.main()
