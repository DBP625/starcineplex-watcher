"""Star Cineplex data source for the current starcineplex.com platform (api.kichole.com).

Since late 2026 the old ticket.cineplexbd.com domain redirects to starcineplex.com, a Next.js
front-end backed by a public JSON API at https://api.kichole.com. Endpoints used (all public GET):

    catalog/api/venues                                  -> branches (Bali Arcade = Chattogram)
    catalog/api/movies?listing=active&orgId={org}       -> now showing + coming soon catalogue
    inventory/api/shows?venueId={venue}&date={date}     -> shows for one branch + date
    inventory/api/shows?movieId={movie}                 -> every show of one movie (ALL venues:
                                                           the API ignores venueId here)
    inventory/api/shows/{show_id}/availability          -> per-seat status with physical columns
    inventory/api/seat-maps/{seat_map_id}               -> hall layout (used for the hall name)

Booking deep link for a show: https://starcineplex.com/shows/{show_id}/seats
"""

from __future__ import annotations

import logging
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from src.api_client import CineplexAPI, CineplexAPIError, matches_movie, row_sort_key
from src.config_loader import EndpointsConfig, MovieConfig
from src.models import MovieListing, Seat, SeatPlan, Showtime

logger = logging.getLogger(__name__)

DHAKA_TZ = timezone(timedelta(hours=6))
CATALOG_TTL_SECONDS = 300.0

# Show statuses that mean "not bookable". Anything else (Selling, Scheduled, Open, ...) counts as
# a live show: an early alert on an unknown status beats silently missing the drop.
DEAD_SHOW_STATUSES = {
    "cancelled",
    "canceled",
    "draft",
    "pendingreview",
    "pending_review",
    "rejected",
    "archived",
    "completed",
    "closed",
    "deleted",
    "expired",
}


class KicholeCineplexClient:
    """DataSource implementation (movies / showtimes / seat_plan / close) for api.kichole.com."""

    def __init__(
        self,
        endpoints: EndpointsConfig,
        movie_cfg: MovieConfig,
        cinema_id: str,
        request_delay_seconds: float = 1.2,
        http: Optional[CineplexAPI] = None,
    ) -> None:
        self.ep = endpoints
        self.movie_cfg = movie_cfg
        self.cinema_id = cinema_id
        self.api_base = endpoints.kichole_api_base.rstrip("/")
        self.site_base = endpoints.kichole_site_base.rstrip("/")
        self.org_id = endpoints.kichole_org_id
        self._venue_id: Optional[str] = endpoints.kichole_venue_id or None
        self.http = http or CineplexAPI(endpoints=endpoints, request_delay_seconds=request_delay_seconds)
        self.http.s.headers.update({"Origin": self.site_base, "Referer": f"{self.site_base}/"})

        self._titles: dict[str, str] = {}
        self._catalog_raw: list[dict[str, Any]] = []
        self._catalog_fetched_at = 0.0
        self._hall_names: dict[str, str] = {}

    # ------------------------------------------------------------------ helpers
    def _get(self, path: str, allow_auth_error: bool = False) -> Any:
        return self.http.get_json(f"{self.api_base}/{path.lstrip('/')}", allow_auth_error=allow_auth_error)

    def venue_id(self) -> str:
        """Configured venue id, or resolve it once from endpoints.kichole.venue_slug."""
        if self._venue_id:
            return self._venue_id
        slug = self.ep.kichole_venue_slug.strip().lower()
        if not slug:
            raise CineplexAPIError("endpoints.kichole.venue_id and venue_slug are both empty")
        venues = self._get("catalog/api/venues")
        for v in venues if isinstance(venues, list) else []:
            if str(v.get("slug", "")).lower() == slug:
                self._venue_id = str(v["id"])
                logger.info("Resolved venue slug %r -> %s", slug, self._venue_id)
                return self._venue_id
        raise CineplexAPIError(f"No Star Cineplex venue with slug {slug!r} in catalog/api/venues")

    def _catalog(self, force: bool = False) -> list[dict[str, Any]]:
        fresh = (time.monotonic() - self._catalog_fetched_at) < CATALOG_TTL_SECONDS
        if self._catalog_raw and fresh and not force:
            return self._catalog_raw
        path = "catalog/api/movies?listing=active"
        if self.org_id:
            path += f"&orgId={self.org_id}"
        data = self._get(path)
        if not isinstance(data, list):
            raise CineplexAPIError(f"Unexpected movies payload type: {type(data).__name__}")
        self._catalog_raw = data
        self._catalog_fetched_at = time.monotonic()
        self._titles = {str(m.get("id")): _en(m.get("title")) for m in data if m.get("id")}
        return data

    def _title_for(self, movie_id: Optional[str]) -> str:
        if not movie_id:
            return ""
        if movie_id not in self._titles:
            # A movie added since the last catalogue fetch: refresh once.
            self._catalog(force=True)
        return self._titles.get(movie_id, "")

    def _hall_name(self, seat_map_id: Optional[str]) -> str:
        if not seat_map_id:
            return ""
        if seat_map_id in self._hall_names:
            return self._hall_names[seat_map_id]
        name = ""
        try:
            data = self._get(f"inventory/api/seat-maps/{seat_map_id}")
            raw = str((data or {}).get("name") or "").strip()
            name = raw[: -len(" Seat Map")] if raw.lower().endswith(" seat map") else raw
        except CineplexAPIError as exc:
            logger.debug("Hall name lookup failed for seat map %s: %s", seat_map_id, exc)
        self._hall_names[seat_map_id] = name
        return name

    def _to_showtime(self, s: dict[str, Any], hall_lookup: bool) -> Showtime:
        sid = str(s.get("id"))
        mid = str(s.get("movieId")) if s.get("movieId") else None
        return Showtime(
            show_id=sid,
            title=self._title_for(mid),
            cinema_id=self.cinema_id,
            date=str(s.get("date") or ""),
            time=_format_time(str(s.get("time") or "")),
            hall=self._hall_name(s.get("seatMapId")) if hall_lookup else "",
            available_seats=s.get("availableSeats") if isinstance(s.get("availableSeats"), int) else None,
            booking_url=f"{self.site_base}/shows/{sid}/seats",
            movie_id=mid,
            raw=s,
        )

    # --------------------------------------------------------------- DataSource
    def movies(self) -> list[MovieListing]:
        """Catalogue entries. Matching movies also get the dates they have live shows at our venue."""
        venue = self.venue_id()
        today = datetime.now(DHAKA_TZ).date().isoformat()
        out: list[MovieListing] = []
        for m in self._catalog():
            mid = str(m.get("id") or "")
            title = _en(m.get("title"))
            if not mid or not title:
                continue
            dates: tuple[str, ...] = ()
            if matches_movie(title, self.movie_cfg, mid):
                shows = self._get(f"inventory/api/shows?movieId={mid}")
                live_dates = {
                    str(s.get("date"))
                    for s in (shows if isinstance(shows, list) else [])
                    # The API ignores venueId when movieId is given: filter the venue here.
                    if s.get("venueId") == venue and _is_live(s) and str(s.get("date", "")) >= today
                }
                dates = tuple(sorted(live_dates))
                if dates:
                    logger.info("%s has live shows at venue on %s", title, ", ".join(dates))
            out.append(
                MovieListing(
                    title=title,
                    movie_id=mid,
                    available_dates=dates,
                    is_coming_soon=bool(m.get("isUpcoming")),
                    raw=m,
                )
            )
        return out

    def showtimes(self, cinema_id: str, date: str, movie_id: Optional[str] = None) -> list[Showtime]:
        venue = self.venue_id()
        data = self._get(f"inventory/api/shows?venueId={venue}&date={date}")
        if not isinstance(data, list):
            raise CineplexAPIError(f"Unexpected shows payload type: {type(data).__name__}")
        out: list[Showtime] = []
        for s in data:
            if s.get("venueId") != venue or str(s.get("date")) != date or not _is_live(s):
                continue
            mid = str(s.get("movieId") or "")
            # Only look up hall names (an extra request each) for shows of the movie we watch.
            target = matches_movie(self._title_for(mid), self.movie_cfg, mid)
            out.append(self._to_showtime(s, hall_lookup=target))
        out.sort(key=lambda sh: str(sh.raw.get("time") or ""))
        return out

    # ------------------------------------------------- multi-movie / multi-branch
    def catalog(self) -> list[MovieListing]:
        """Now-showing + coming-soon catalogue (no extra show requests)."""
        out = []
        for m in self._catalog():
            mid, title = str(m.get("id") or ""), _en(m.get("title"))
            if mid and title:
                out.append(MovieListing(title=title, movie_id=mid, is_coming_soon=bool(m.get("isUpcoming")), raw=m))
        return out

    def venues(self) -> list[dict[str, str]]:
        """Star Cineplex branches: [{'id','name','slug'}]."""
        if not getattr(self, "_venues", None):
            data = self._get("catalog/api/venues")
            org = self.org_id
            self._venues = [
                {"id": str(v["id"]), "name": _en(v.get("name")), "slug": str(v.get("slug") or "")}
                for v in (data if isinstance(data, list) else [])
                if v.get("isActive", True) and (not org or v.get("ownerOrgId") in (None, org))
            ]
        return list(self._venues)

    def movie_shows(self, movie_id: str, venue_ids: list[str]) -> list[Showtime]:
        """Every live, upcoming show of one movie at the given branches (one request)."""
        data = self._get(f"inventory/api/shows?movieId={movie_id}")
        if not isinstance(data, list):
            raise CineplexAPIError(f"Unexpected shows payload type: {type(data).__name__}")
        today = datetime.now(DHAKA_TZ).date().isoformat()
        wanted = set(venue_ids)
        out: list[Showtime] = []
        for s in data:
            # The API ignores venueId when movieId is given: filter the branches here.
            if s.get("venueId") not in wanted or not _is_live(s) or str(s.get("date", "")) < today:
                continue
            # cinema_id carries the branch id here (not the config label) so shows group by branch.
            out.append(replace(self._to_showtime(s, hall_lookup=True), cinema_id=str(s.get("venueId"))))
        return out

    def seat_plan(self, show_id: str, cinema_id: str = "", date: str = "") -> SeatPlan:
        data = self._get(f"inventory/api/shows/{show_id}/availability", allow_auth_error=True)
        return normalise_availability(data, show_id=show_id)

    def close(self) -> None:
        self.http.close()


def normalise_availability(data: Any, show_id: str = "") -> SeatPlan:
    """Convert an /availability payload into a SeatPlan ordered front (screen) -> back.

    Seat ids keep the printed label (e.g. "H9") while `col` is the PHYSICAL column, so contiguity
    and centre scoring follow the real hall geometry even when labels run right-to-left.
    """
    if not isinstance(data, dict):
        raise CineplexAPIError("Unexpected availability payload")
    seats: list[Seat] = []
    for s in data.get("seats") or []:
        row = str(s.get("row") or "").strip().upper()
        col = s.get("column")
        label = str(s.get("label") or s.get("seatId") or "").strip()
        if not row or not isinstance(col, int) or not label:
            continue
        status = str(s.get("status") or "").strip().lower()
        available = status == "available" and not s.get("onlineLocked") and not s.get("onlineHold")
        seats.append(Seat(row=row, col=col, seat_id=label, available=available, category=str(s.get("category") or "")))

    present = {s.row for s in seats}
    row_order = _front_to_back_rows(data, present)
    cols = [s.col for s in seats]
    return SeatPlan(
        show_id=show_id or str(data.get("showId") or ""),
        seats=tuple(seats),
        row_order=row_order,
        min_col=min(cols) if cols else None,
        max_col=max(cols) if cols else None,
    )


def _front_to_back_rows(data: dict[str, Any], present: set[str]) -> tuple[str, ...]:
    """Row order nearest-screen first.

    sectionBands lists rows in stored order; the site draws the screen at the top and shows rows
    reversed when orientation.reverseRowOrder is true (verified on Bali Arcade: bands L..A,
    reverse=true, row A is beside the screen). Falls back to A..Z (A = front at Star Cineplex).
    """
    stored: list[str] = []
    for band in data.get("sectionBands") or []:
        for r in band.get("rows") or []:
            r = str(r).strip().upper()
            if r and r not in stored:
                stored.append(r)
    if stored and set(stored) >= present:
        reverse = bool((data.get("orientation") or {}).get("reverseRowOrder"))
        ordered = list(reversed(stored)) if reverse else stored
        return tuple(r for r in ordered if r in present)
    return tuple(sorted(present, key=row_sort_key))


def _is_live(show: dict[str, Any]) -> bool:
    status = str(show.get("status") or "").strip().lower().replace(" ", "")
    return status not in DEAD_SHOW_STATUSES


def _en(value: Any) -> str:
    if isinstance(value, dict):
        return str(value.get("en") or value.get("bn") or "").strip()
    return str(value or "").strip()


def _format_time(hhmm: str) -> str:
    """'19:30' -> '7:30 PM' (leaves anything unparseable untouched)."""
    try:
        return datetime.strptime(hhmm.strip(), "%H:%M").strftime("%I:%M %p").lstrip("0")
    except ValueError:
        return hhmm
