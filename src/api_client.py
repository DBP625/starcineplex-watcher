"""JSON-first Star Cineplex API client with schema normalization and polite pacing."""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Optional

import requests

from src.config_loader import EndpointsConfig, MovieConfig
from src.models import MovieListing, Seat, SeatPlan, Showtime

logger = logging.getLogger(__name__)

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.cineplexbd.com/",
}

UNAVAILABLE_STATUSES = {
    "booked",
    "sold",
    "blocked",
    "unavailable",
    "reserved",
    "hold",
    "held",
    "locked",
    "occupied",
    "disabled",
    "aisle",
    "empty",
    "gap",
    "1",
    "false",
}

AVAILABLE_STATUSES = {
    "available",
    "free",
    "open",
    "vacant",
    "0",
    "true",
    "",
}

SEAT_LABEL_RE = re.compile(r"^([A-Za-z]+)\s*-?\s*(\d+)$")
DATE_ISO_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")


class CineplexAPIError(RuntimeError):
    """Raised when an API call fails unexpectedly."""


class SeatMapAuthRequiredError(CineplexAPIError):
    """Raised when the seat plan endpoint requires authentication/login."""


class CineplexAPI:
    """HTTP JSON client for Star Cineplex booking endpoints."""

    def __init__(
        self,
        endpoints: EndpointsConfig,
        request_delay_seconds: float = 1.2,
        max_retries: int = 2,
        session: Optional[requests.Session] = None,
    ) -> None:
        self.ep = endpoints
        self.request_delay_seconds = max(0.0, request_delay_seconds)
        self.max_retries = max(0, max_retries)
        self._owns_session = session is None
        self.s = session or requests.Session()
        self.s.headers.update(DEFAULT_HEADERS)
        if endpoints.extra_headers:
            self.s.headers.update(endpoints.extra_headers)
        self._last_request_ts = 0.0

    def __enter__(self) -> "CineplexAPI":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_session:
            self.s.close()

    def _pace(self) -> None:
        if self.request_delay_seconds <= 0 or self._last_request_ts == 0:
            return
        elapsed = time.monotonic() - self._last_request_ts
        remaining = self.request_delay_seconds - elapsed
        if remaining > 0:
            time.sleep(remaining)

    def _request_json(self, url: str, method: Optional[str] = None, allow_auth_error: bool = False) -> Any:
        http_method = (method or self.ep.method or "GET").upper()
        last_exc: Optional[Exception] = None

        for attempt in range(self.max_retries + 1):
            self._pace()
            self._last_request_ts = time.monotonic()
            try:
                resp = self.s.request(http_method, url, timeout=self.ep.timeout_seconds)
            except requests.RequestException as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    time.sleep(1.5 * (2**attempt))
                    continue
                raise CineplexAPIError(f"Network error requesting {url}: {exc}") from exc

            if resp.status_code in (401, 403):
                if allow_auth_error:
                    raise SeatMapAuthRequiredError(
                        f"Seat map endpoint returned HTTP {resp.status_code} (login required)"
                    )
                raise CineplexAPIError(f"HTTP {resp.status_code} unauthorized for {url}")

            if resp.status_code in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                backoff = min(10.0, 1.5 * (2**attempt))
                logger.warning("Transient HTTP %s from %s; retrying in %.1fs", resp.status_code, url, backoff)
                time.sleep(backoff)
                continue

            try:
                resp.raise_for_status()
            except requests.HTTPError as exc:
                raise CineplexAPIError(f"HTTP error {resp.status_code} from {url}: {exc}") from exc

            content_type = (resp.headers.get("Content-Type") or "").lower()
            if allow_auth_error and "text/html" in content_type and "login" in resp.text[:2000].lower():
                raise SeatMapAuthRequiredError("Seat map redirected to HTML login page")

            try:
                return resp.json()
            except ValueError as exc:
                raise CineplexAPIError(
                    f"Non-JSON response from {url} (content-type={content_type!r})"
                ) from exc

        raise CineplexAPIError(f"Failed requesting {url}: {last_exc}")

    def get_json(self, url: str, allow_auth_error: bool = False) -> Any:
        """Public GET helper with the same pacing, retry and auth handling as configured endpoints."""
        return self._request_json(url, method="GET", allow_auth_error=allow_auth_error)

    def movies(self) -> list[MovieListing]:
        if not self.ep.is_configured("movies"):
            return []
        data = self._request_json(self.ep.movies)
        return normalise_movies(data)

    def showtimes(self, cinema_id: str, date: str, movie_id: Optional[str] = None) -> list[Showtime]:
        if not self.ep.is_configured("showtimes"):
            raise CineplexAPIError("endpoints.showtimes is not configured")
        url = _format_template(
            self.ep.showtimes,
            cinema=cinema_id,
            cinema_id=cinema_id,
            branch=cinema_id,
            date=date,
            movie_id=movie_id or "",
        )
        data = self._request_json(url)
        return normalise_shows(
            data,
            cinema_id=cinema_id,
            default_date=date,
            default_booking_url=self.ep.booking_url,
        )

    def seat_plan(self, show_id: str, cinema_id: str = "", date: str = "") -> SeatPlan:
        if not self.ep.seat_map_public:
            raise SeatMapAuthRequiredError("endpoints.seat_map_public is false")
        if not self.ep.is_configured("seatplan"):
            raise CineplexAPIError("endpoints.seatplan is not configured")
        url = _format_template(
            self.ep.seatplan,
            show_id=show_id,
            showId=show_id,
            cinema=cinema_id,
            cinema_id=cinema_id,
            date=date,
        )
        data = self._request_json(url, allow_auth_error=True)
        return normalise_seats(data, show_id=show_id)


def _format_template(template: str, **kwargs: Any) -> str:
    """Safe format that ignores unused placeholders while filling present ones."""
    result = template
    for key, val in kwargs.items():
        token = "{" + key + "}"
        if token in result:
            result = result.replace(token, str(val))
    return result


def matches_movie(
    title: str,
    movie_cfg: MovieConfig,
    movie_id: Optional[str] = None,
) -> bool:
    """Return True if a showtime/movie matches target movie criteria without false positives."""
    if movie_cfg.site_movie_id and movie_id is not None:
        if str(movie_id).strip() == str(movie_cfg.site_movie_id).strip():
            return True

    norm = (title or "").strip().lower()
    if not norm:
        return False

    for bad in movie_cfg.exclude_match:
        if bad in norm:
            return False

    return any(kw in norm for kw in movie_cfg.title_match)


def _extract_items(data: Any, candidate_keys: tuple[str, ...]) -> list[Any]:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in candidate_keys:
            val = data.get(key)
            if isinstance(val, list):
                return val
            if isinstance(val, dict):
                nested = _extract_items(val, candidate_keys)
                if nested:
                    return nested
    return []


def _extract_dates(obj: dict[str, Any]) -> tuple[str, ...]:
    found: list[str] = []
    for key in ("availableDates", "dates", "showDates", "releaseDates", "scheduleDates"):
        val = obj.get(key)
        if isinstance(val, list):
            for entry in val:
                if isinstance(entry, str):
                    m = DATE_ISO_RE.search(entry)
                    if m and m.group(1) not in found:
                        found.append(m.group(1))
                elif isinstance(entry, dict):
                    d = entry.get("date") or entry.get("showDate") or entry.get("value")
                    if d:
                        m = DATE_ISO_RE.search(str(d))
                        if m and m.group(1) not in found:
                            found.append(m.group(1))
    return tuple(found)


def normalise_movies(data: Any) -> list[MovieListing]:
    """Normalize varied movie list JSON responses into MovieListing objects."""
    items = _extract_items(data, ("data", "movies", "items", "results", "nowShowing", "films"))
    out: list[MovieListing] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        title = str(
            it.get("movieName")
            or it.get("title")
            or it.get("name")
            or it.get("filmTitle")
            or ""
        ).strip()
        if not title:
            continue
        mid = it.get("movieId") or it.get("id") or it.get("movie_id") or it.get("code")
        status = str(it.get("status") or it.get("category") or "").lower()
        is_coming_soon = bool(
            it.get("isComingSoon")
            or it.get("comingSoon")
            or "coming" in status
            or "upcoming" in status
        )
        out.append(
            MovieListing(
                title=title,
                movie_id=str(mid) if mid is not None else None,
                available_dates=_extract_dates(it),
                is_coming_soon=is_coming_soon,
                raw=it,
            )
        )
    return out


def normalise_shows(
    data: Any,
    cinema_id: str,
    default_date: str,
    default_booking_url: str = "https://ticket.cineplexbd.com/",
) -> list[Showtime]:
    """Flatten varied showtime JSON shapes into normalized Showtime objects."""
    items = _extract_items(
        data,
        ("data", "shows", "showtimes", "movies", "schedule", "items", "results"),
    )
    out: list[Showtime] = []
    seen_ids: set[str] = set()

    for it in items:
        if not isinstance(it, dict):
            continue
        parent_title = str(
            it.get("movieName") or it.get("title") or it.get("movie_title") or it.get("name") or ""
        ).strip()
        parent_movie_id = it.get("movieId") or it.get("movie_id")
        parent_date = _normalise_date_str(it.get("date") or it.get("showDate")) or default_date
        nested = it.get("shows") or it.get("showtimes") or it.get("schedules")
        records = nested if isinstance(nested, list) else [it]

        for s in records:
            if not isinstance(s, dict):
                continue
            sid = s.get("showId") or s.get("show_id") or s.get("scheduleId") or s.get("id")
            if sid is None or str(sid).strip() == "":
                continue
            sid_str = str(sid).strip()
            if sid_str in seen_ids:
                continue
            seen_ids.add(sid_str)

            title = str(
                s.get("movieName") or s.get("title") or s.get("movie_title") or parent_title
            ).strip()
            show_date = (
                _normalise_date_str(s.get("showDate") or s.get("date"))
                or parent_date
                or default_date
            )
            show_time = str(
                s.get("showTime") or s.get("time") or s.get("startTime") or s.get("show_time") or ""
            ).strip()
            hall = str(
                s.get("hallName")
                or s.get("hall")
                or s.get("screenName")
                or s.get("screen")
                or s.get("auditorium")
                or ""
            ).strip()
            avail = _parse_optional_int(
                s.get("availableSeats")
                if "availableSeats" in s
                else s.get("available_seats", s.get("seatsAvailable"))
            )
            mid = s.get("movieId") or s.get("movie_id") or parent_movie_id
            booking_url = str(
                s.get("bookingUrl") or s.get("booking_url") or s.get("url") or default_booking_url
            ).strip()

            out.append(
                Showtime(
                    show_id=sid_str,
                    title=title,
                    cinema_id=str(s.get("cinemaId") or s.get("branchId") or cinema_id),
                    date=show_date,
                    time=show_time,
                    hall=hall,
                    available_seats=avail,
                    booking_url=booking_url,
                    movie_id=str(mid) if mid is not None else None,
                    raw=s,
                )
            )
    return out


def _normalise_date_str(val: Any) -> Optional[str]:
    if not val:
        return None
    m = DATE_ISO_RE.search(str(val))
    return m.group(1) if m else None


def _parse_optional_int(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _is_seat_available(seat_dict: dict[str, Any]) -> Optional[bool]:
    """Return True if available, False if booked/blocked, None if non-seat spacer."""
    seat_type = str(seat_dict.get("type") or seat_dict.get("seatType") or "").strip().lower()
    if seat_type in ("aisle", "spacer", "gap", "empty", "walkway", "blank"):
        return None

    for bool_key in ("isAvailable", "available", "is_available"):
        if bool_key in seat_dict and seat_dict[bool_key] is not None:
            return bool(seat_dict[bool_key])
    for booked_key in ("isBooked", "booked", "isSold", "sold", "isBlocked", "blocked"):
        if booked_key in seat_dict and seat_dict[booked_key] is not None:
            return not bool(seat_dict[booked_key])

    status_raw = seat_dict.get("status")
    if status_raw is None:
        status_raw = seat_dict.get("state")
    if status_raw is None:
        return True

    status = str(status_raw).strip().lower()
    if status in UNAVAILABLE_STATUSES:
        return False
    if status in AVAILABLE_STATUSES:
        return True
    # Unknown status string: treat conservatively as unavailable unless clearly open
    return "avail" in status or "free" in status or "open" in status


def _parse_seat_entry(entry: dict[str, Any], default_row: str = "") -> Optional[Seat]:
    avail = _is_seat_available(entry)
    if avail is None:
        return None

    row = str(entry.get("rowName") or entry.get("row") or entry.get("rowLabel") or default_row).strip().upper()
    col_raw = entry.get("seatNo")
    if col_raw is None:
        col_raw = entry.get("col")
    if col_raw is None:
        col_raw = entry.get("column")
    if col_raw is None:
        col_raw = entry.get("number")
    if col_raw is None:
        col_raw = entry.get("seatNumber")

    label = str(entry.get("seatId") or entry.get("seatName") or entry.get("label") or entry.get("id") or "").strip()

    col: Optional[int] = None
    if col_raw is not None:
        m_num = re.search(r"(\d+)$", str(col_raw).strip())
        if m_num:
            col = int(m_num.group(1))
        if not row:
            m_lbl = SEAT_LABEL_RE.match(str(col_raw).strip())
            if m_lbl:
                row = m_lbl.group(1).upper()

    if (not row or col is None) and label:
        m_lbl = SEAT_LABEL_RE.match(label)
        if m_lbl:
            row = row or m_lbl.group(1).upper()
            col = col if col is not None else int(m_lbl.group(2))

    if not row or col is None:
        return None

    seat_id = f"{row}{col}"
    category = str(entry.get("category") or entry.get("tier") or entry.get("seatClass") or "").strip()
    return Seat(row=row, col=col, seat_id=seat_id, available=avail, category=category)


def normalise_seats(data: Any, show_id: str = "") -> SeatPlan:
    """Normalize seat plan JSON into a SeatPlan preserving full hall geometry."""
    rows_payload = _extract_items(
        data,
        ("seatPlan", "seat_plan", "rows", "seatRows", "seats", "layout", "data"),
    )
    seats: list[Seat] = []
    seen_seat_ids: set[str] = set()
    row_order: list[str] = []

    for item in rows_payload:
        if isinstance(item, list):
            for cell in item:
                if isinstance(cell, dict):
                    seat = _parse_seat_entry(cell)
                    if seat and seat.seat_id not in seen_seat_ids:
                        seen_seat_ids.add(seat.seat_id)
                        seats.append(seat)
                        if seat.row not in row_order:
                            row_order.append(seat.row)
        elif isinstance(item, dict):
            nested_seats = item.get("seats") or item.get("columns") or item.get("items")
            if isinstance(nested_seats, list):
                row_label = str(
                    item.get("rowName") or item.get("row") or item.get("rowLabel") or item.get("name") or ""
                ).strip().upper()
                if row_label and row_label not in row_order:
                    row_order.append(row_label)
                for s_dict in nested_seats:
                    if isinstance(s_dict, dict):
                        seat = _parse_seat_entry(s_dict, default_row=row_label)
                        if seat and seat.seat_id not in seen_seat_ids:
                            seen_seat_ids.add(seat.seat_id)
                            seats.append(seat)
                            if seat.row not in row_order:
                                row_order.append(seat.row)
            else:
                seat = _parse_seat_entry(item)
                if seat and seat.seat_id not in seen_seat_ids:
                    seen_seat_ids.add(seat.seat_id)
                    seats.append(seat)
                    if seat.row not in row_order:
                        row_order.append(seat.row)

    # Sort row_order naturally (A..Z, AA..ZZ, or numeric) if flat seats arrived unsorted
    if row_order and not _looks_ordered_rows(row_order):
        row_order = sorted(row_order, key=row_sort_key)

    cols = [s.col for s in seats]
    return SeatPlan(
        show_id=show_id,
        seats=tuple(seats),
        row_order=tuple(row_order),
        min_col=min(cols) if cols else None,
        max_col=max(cols) if cols else None,
    )


def normalise_available_seats(data: Any) -> list[dict[str, Any]]:
    """Spec §6 convenience helper: return [{'row': 'H', 'col': 7, 'id': 'H7'}] of available seats."""
    plan = normalise_seats(data)
    return [{"row": s.row, "col": s.col, "id": s.seat_id} for s in plan.available_seats]


def row_sort_key(row_label: str) -> tuple[int, int, str]:
    """Natural sort key for cinema row labels: A < B < ... < Z < AA < AB (or numeric)."""
    cleaned = row_label.strip().upper()
    if cleaned.isdigit():
        return (0, int(cleaned), cleaned)
    if cleaned.isalpha():
        return (1, len(cleaned), cleaned)
    return (2, len(cleaned), cleaned)


def _looks_ordered_rows(rows: list[str]) -> bool:
    if len(rows) <= 1:
        return True
    keys = [row_sort_key(r) for r in rows]
    return keys == sorted(keys) or keys == sorted(keys, reverse=True)
