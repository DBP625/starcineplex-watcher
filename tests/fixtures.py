"""Realistic Star Cineplex Chattogram mock payloads and MockCineplexClient."""

from __future__ import annotations

from typing import Any, Optional

from src.api_client import normalise_movies, normalise_seats, normalise_shows
from src.models import MovieListing, SeatPlan, Showtime


def make_hall_payload(
    rows: tuple[str, ...] = ("A", "B", "C", "D", "E", "F", "G", "H", "I"),
    cols: int = 18,
    booked: Optional[set[str]] = None,
) -> dict[str, Any]:
    """Build a realistic Star Cineplex row-grouped seat plan JSON payload."""
    booked_set = booked or set()
    seat_rows = []
    for r in rows:
        seats = []
        for c in range(1, cols + 1):
            sid = f"{r}{c}"
            seats.append(
                {
                    "seatNo": c,
                    "seatId": sid,
                    "status": "booked" if sid in booked_set else "available",
                }
            )
        seat_rows.append({"rowName": r, "seats": seats})
    return {"status": "ok", "seatPlan": seat_rows}


SAMPLE_MOVIES_PAYLOAD: dict[str, Any] = {
    "data": [
        {
            "movieId": "mv_doomsday_2026",
            "movieName": "Avengers: Doomsday",
            "status": "now_showing",
            "availableDates": ["2026-12-17", "2026-12-18"],
        },
        {
            "movieId": "mv_other_1",
            "movieName": "Avengers: Doomsday Trailer Launch",
            "status": "coming_soon",
            "availableDates": ["2026-12-15"],
        },
        {
            "movieId": "mv_other_2",
            "movieName": "Dune: Messiah",
            "status": "now_showing",
            "availableDates": ["2026-12-18"],
        },
    ]
}

SAMPLE_SHOWTIMES_DEC18: dict[str, Any] = {
    "data": [
        {
            "movieId": "mv_doomsday_2026",
            "movieName": "Avengers: Doomsday",
            "shows": [
                {
                    "showId": "ctg_18_1330",
                    "showTime": "1:30 PM",
                    "hallName": "Hall 1",
                    "availableSeats": 44,
                    "bookingUrl": "https://ticket.cineplexbd.com/show/ctg_18_1330",
                },
                {
                    "showId": "ctg_18_1930",
                    "showTime": "7:30 PM",
                    "hallName": "Hall 2",
                    "availableSeats": 29,
                    "bookingUrl": "https://ticket.cineplexbd.com/show/ctg_18_1930",
                },
                {
                    "showId": "ctg_18_2230",
                    "showTime": "10:30 PM",
                    "hallName": "Hall 2",
                    "availableSeats": 51,
                    "bookingUrl": "https://ticket.cineplexbd.com/show/ctg_18_2230",
                },
            ],
        },
        {
            "movieId": "mv_other_2",
            "movieName": "Dune: Messiah",
            "shows": [
                {
                    "showId": "ctg_18_dune",
                    "showTime": "4:30 PM",
                    "hallName": "Hall 3",
                    "availableSeats": 80,
                }
            ],
        },
    ]
}


class MockCineplexClient:
    """In-memory DataSource for `--mock` dry-runs and automated tests."""

    def __init__(self) -> None:
        self._movies = normalise_movies(SAMPLE_MOVIES_PAYLOAD)
        self._shows_by_date: dict[str, list[Showtime]] = {
            "2026-12-18": normalise_shows(
                SAMPLE_SHOWTIMES_DEC18,
                cinema_id="chattogram",
                default_date="2026-12-18",
            ),
        }
        # Hall 2 (7:30 PM): H9, H10, H11 are open dead-centre deep back row (rows A..I, I is back wall)
        booked_h2 = {
            f"{r}{c}"
            for r in ("A", "B", "C", "D", "E", "F")
            for c in range(1, 19)
        } | {"H7", "H8", "G7", "G8", "I9", "I10"}
        # Hall 1 (1:30 PM): only side/front seats left
        booked_h1 = {
            f"{r}{c}"
            for r in ("E", "F", "G", "H", "I")
            for c in range(1, 19)
        }
        self._plans: dict[str, SeatPlan] = {
            "ctg_18_1930": normalise_seats(make_hall_payload(booked=booked_h2), show_id="ctg_18_1930"),
            "ctg_18_1330": normalise_seats(make_hall_payload(booked=booked_h1), show_id="ctg_18_1330"),
            "ctg_18_2230": normalise_seats(make_hall_payload(booked=booked_h1), show_id="ctg_18_2230"),
        }

    def movies(self) -> list[MovieListing]:
        return list(self._movies)

    def showtimes(self, cinema_id: str, date: str, movie_id: Optional[str] = None) -> list[Showtime]:
        return list(self._shows_by_date.get(date, []))

    def seat_plan(self, show_id: str, cinema_id: str = "", date: str = "") -> SeatPlan:
        return self._plans.get(show_id, SeatPlan(show_id=show_id, seats=()))

    def close(self) -> None:
        pass
