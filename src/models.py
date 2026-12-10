"""Core data models for Doomsday Watcher."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass(frozen=True)
class MovieListing:
    """Normalized movie entry from movies endpoint or page."""

    title: str
    movie_id: Optional[str] = None
    available_dates: tuple[str, ...] = ()
    is_coming_soon: bool = False
    raw: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True)
class Showtime:
    """Normalized showtime entry for a specific (movie, cinema, date)."""

    show_id: str
    title: str
    cinema_id: str
    date: str
    time: str = ""
    hall: str = ""
    available_seats: Optional[int] = None
    booking_url: Optional[str] = None
    movie_id: Optional[str] = None
    raw: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True)
class Seat:
    """Single seat in a cinema hall layout."""

    row: str
    col: int
    seat_id: str
    available: bool = True
    category: str = ""

    @property
    def id(self) -> str:
        """Alias matching the spec dictionary format."""
        return self.seat_id


@dataclass(frozen=True)
class SeatPlan:
    """Complete normalized seat map with hall geometry context."""

    show_id: str
    seats: tuple[Seat, ...]
    row_order: tuple[str, ...] = ()  # Ordered front -> back (screen at index 0)
    min_col: Optional[int] = None
    max_col: Optional[int] = None

    @property
    def available_seats(self) -> list[Seat]:
        return [s for s in self.seats if s.available]


@dataclass(frozen=True)
class SeatBlock:
    """Scored contiguous block of seats (e.g., 3 adjacent seats in one row)."""

    row: str
    seats: tuple[Seat, ...]
    score: float  # 0..100
    row_score: float
    center_score: float
    edge_score: float
    row_space_score: float
    reason: str

    @property
    def seat_ids(self) -> list[str]:
        return [s.seat_id for s in self.seats]

    @property
    def label(self) -> str:
        # Halls may number seats right-to-left (physical col order K9, K8, K7): print ascending.
        return ", ".join(sorted(self.seat_ids, key=_natural_key))


def _natural_key(seat_id: str) -> tuple[str, int, str]:
    head = seat_id.rstrip("0123456789")
    tail = seat_id[len(head):]
    return (head, int(tail) if tail else -1, seat_id)


@dataclass(frozen=True)
class SeatRecommendation:
    """Best seat block + non-overlapping backups for a showtime."""

    show_id: str
    best: SeatBlock
    backups: tuple[SeatBlock, ...] = ()
    total_available: int = 0


@dataclass(frozen=True)
class DiffEvent:
    """State change detected between polls."""

    event_type: str  # "DROP" | "NEW_SHOWTIME" | "SEAT_IMPROVED"
    watch_key: str   # e.g. "<movie_id>|<branch_id>|2026-12-18"
    cinema_id: str
    date: str
    showtimes: tuple[Showtime, ...]
    all_open_showtimes: tuple[Showtime, ...] = ()
    recommendation: Optional[SeatRecommendation] = None
    featured_showtime: Optional[Showtime] = None
    seat_map_status: str = "ok"  # "ok" | "private" | "unavailable" | "no_group"
    previous_best_score: Optional[float] = None
    movie_title: str = ""        # e.g. "Avengers: Doomsday" (alert headline)
    cinema_name: str = ""        # e.g. "Star Cineplex Bali Arcade, Chattogram"
