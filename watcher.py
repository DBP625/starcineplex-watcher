"""Doomsday Watcher — Main 60s polling loop and CLI entrypoint."""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional, Protocol

from src.api_client import (
    CineplexAPI,
    CineplexAPIError,
    SeatMapAuthRequiredError,
    matches_movie,
)
from src.config_loader import AppConfig, MovieConfig, load_config
from src.kichole_client import KicholeCineplexClient
from src.telegram_bot import TelegramBot
from src.differ import (
    diff_showtimes,
    load as load_state,
    mark as mark_alerted,
    record_delivery,
    save as save_state,
    seat_improved,
)
from src.models import DiffEvent, MovieListing, SeatPlan, SeatRecommendation, Showtime
from src.notifier import AlertDispatcher
from src.playwright_client import (
    PlaywrightCineplexClient,
    PlaywrightFallbackError,
    sniff_endpoints,
)
from src.seat_scorer import recommend_seats

logger = logging.getLogger("doomsday_watcher")


class DataSource(Protocol):
    def movies(self) -> list[MovieListing]: ...
    def showtimes(self, cinema_id: str, date: str, movie_id: Optional[str] = None) -> list[Showtime]: ...
    def seat_plan(self, show_id: str, cinema_id: str = "", date: str = "") -> SeatPlan: ...
    def close(self) -> None: ...


class HybridCineplexSource:
    """JSON-first data source with automatic fallback to Playwright when needed."""

    def __init__(
        self,
        cfg: AppConfig,
        api_client: Optional[CineplexAPI] = None,
        pw_client: Optional[PlaywrightCineplexClient] = None,
    ) -> None:
        self.cfg = cfg
        self.api = api_client or CineplexAPI(
            endpoints=cfg.endpoints,
            request_delay_seconds=cfg.watch.request_delay_seconds,
        )
        self.pw = pw_client
        self._seat_map_private_detected = not cfg.endpoints.seat_map_public

    def _get_playwright(self) -> Optional[PlaywrightCineplexClient]:
        if not self.cfg.playwright.enabled:
            return None
        if self.pw is None:
            self.pw = PlaywrightCineplexClient(
                endpoints=self.cfg.endpoints,
                pw_config=self.cfg.playwright,
                cinema_match=self.cfg.watch.cinema_match,
            )
        return self.pw

    def movies(self) -> list[MovieListing]:
        if self.cfg.endpoints.is_configured("movies"):
            try:
                return self.api.movies()
            except CineplexAPIError as exc:
                logger.warning("JSON movies endpoint failed (%s); trying Playwright fallback", exc)
        pw = self._get_playwright()
        if pw is not None:
            try:
                return pw.movies()
            except PlaywrightFallbackError as exc:
                logger.warning("Playwright movies fallback failed: %s", exc)
        return []

    def showtimes(self, cinema_id: str, date: str, movie_id: Optional[str] = None) -> list[Showtime]:
        if self.cfg.endpoints.is_configured("showtimes"):
            try:
                return self.api.showtimes(cinema_id=cinema_id, date=date, movie_id=movie_id)
            except CineplexAPIError as exc:
                logger.warning("JSON showtimes failed for %s (%s); falling back to Playwright", date, exc)

        pw = self._get_playwright()
        if pw is None:
            raise CineplexAPIError(
                "endpoints.showtimes is not configured and Playwright fallback is disabled"
            )
        return pw.showtimes(cinema_id=cinema_id, date=date, movie_id=movie_id)

    def seat_plan(self, show_id: str, cinema_id: str = "", date: str = "") -> SeatPlan:
        if self._seat_map_private_detected:
            raise SeatMapAuthRequiredError("Seat map marked private/login-gated")

        if self.cfg.endpoints.is_configured("seatplan"):
            try:
                return self.api.seat_plan(show_id=show_id, cinema_id=cinema_id, date=date)
            except SeatMapAuthRequiredError:
                self._seat_map_private_detected = True
                raise
            except CineplexAPIError as exc:
                logger.warning("JSON seat_plan failed for %s (%s); trying Playwright fallback", show_id, exc)

        pw = self._get_playwright()
        if pw is None:
            raise CineplexAPIError("endpoints.seatplan not configured and Playwright disabled")
        try:
            return pw.seat_plan(show_id=show_id, cinema_id=cinema_id, date=date)
        except SeatMapAuthRequiredError:
            self._seat_map_private_detected = True
            raise

    def close(self) -> None:
        self.api.close()
        if self.pw is not None:
            self.pw.close()


@dataclass(frozen=True)
class WatchTarget:
    """One movie on the watch list."""

    key: str            # stable id used in state keys (movie id, or first keyword)
    title: str
    movie_cfg: MovieConfig
    baseline: bool = False  # just added: record what's on sale silently, alert only on changes


@dataclass(frozen=True)
class Venue:
    id: str
    name: str           # display name, e.g. "Star Cineplex Bali Arcade, Chattogram"


@dataclass
class ShowGroup:
    """Open shows of one movie at one branch on one date: the unit we diff and alert on."""

    key: str
    target: WatchTarget
    venue: Venue
    date: str
    shows: list[Showtime] = field(default_factory=list)


# Seat maps re-read per cycle for shows already on sale. Spreads the work so no single cycle
# gets long: the Telegram bot can't answer while a cycle is running.
MAX_SEAT_RECHECKS_PER_CYCLE = 5


class WatcherEngine:
    """Orchestrates poll cycles over a watch list of movies x branches:
    fetch -> group -> score -> diff -> alert."""

    def __init__(
        self,
        cfg: AppConfig,
        source: DataSource,
        dispatcher: AlertDispatcher,
    ) -> None:
        self.cfg = cfg
        self.source = source
        self.dispatcher = dispatcher
        # False when every fetch in the last cycle failed (site down, API changed, ...).
        self.last_cycle_ok = True
        self.last_cycle_error = ""
        # Snapshot of the last cycle for the Telegram bot (/status, /shows, /seats).
        self.last_check_at: Optional[datetime] = None
        self.last_groups: dict[str, ShowGroup] = {}
        self.last_targets: list[WatchTarget] = []
        self.last_venues: list[Venue] = []
        # Seat settings from config.yaml; /group and /pref override them via state["settings"].
        self._base_group_size = cfg.seats.group_size
        self._base_preference = cfg.seats.preference
        self.paused = False
        self._venue_cache: Optional[list[dict[str, str]]] = None
        self._seat_checked_at: dict[str, float] = {}  # group key -> time.monotonic()

    # ------------------------------------------------------------ capabilities
    @property
    def multi_branch(self) -> bool:
        """True for the starcineplex.com API (any movie, any branch)."""
        return hasattr(self.source, "movie_shows")

    def is_past_watch_until(self, now: Optional[datetime] = None) -> bool:
        cutoff = self.cfg.watch.watch_until
        if cutoff is None:
            return False
        current = now or datetime.now(timezone.utc)
        if cutoff.tzinfo is None:
            cutoff = cutoff.replace(tzinfo=timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        return current > cutoff

    # -------------------------------------------------------- watch list / branches
    def default_watch(self) -> dict[str, Any]:
        m = self.cfg.movie
        title = m.title or (m.title_match[0].title() if m.title_match else "Movie")
        return {"movie_id": m.site_movie_id, "title": title, "match": list(m.title_match)}

    def watches(self, state: dict[str, Any]) -> list[dict[str, Any]]:
        w = (state.get("settings") or {}).get("watches")
        return [dict(x) for x in w] if isinstance(w, list) else [self.default_watch()]

    def targets(self, state: dict[str, Any]) -> list[WatchTarget]:
        out: list[WatchTarget] = []
        for w in self.watches(state):
            mid = str(w["movie_id"]) if w.get("movie_id") else None
            match = [str(k).lower() for k in (w.get("match") or []) if str(k).strip()]
            if not mid and not match:
                continue
            mc = MovieConfig(
                title_match=match,
                exclude_match=self.cfg.movie.exclude_match,
                site_movie_id=mid,
                title=str(w.get("title") or ""),
            )
            out.append(
                WatchTarget(
                    key=(mid or match[0]).lower(),
                    title=mc.title or match[0].title(),
                    movie_cfg=mc,
                    baseline=bool(w.get("baseline")),
                )
            )
        return out

    def all_venues(self) -> list[dict[str, str]]:
        """Every branch the source knows ([] for single-cinema sources)."""
        if not self.multi_branch:
            return []
        if self._venue_cache is None:
            self._venue_cache = self.source.venues()  # type: ignore[attr-defined]
        return list(self._venue_cache)

    def default_venue_ids(self) -> list[str]:
        if not self.multi_branch:
            return [self.cfg.watch.cinema_id]
        return [self.source.venue_id()]  # type: ignore[attr-defined]

    def venue_ids(self, state: dict[str, Any]) -> list[str]:
        v = (state.get("settings") or {}).get("venues")
        return [str(x) for x in v] if isinstance(v, list) and v else self.default_venue_ids()

    def venues(self, state: dict[str, Any]) -> list[Venue]:
        ids = self.venue_ids(state)
        if not self.multi_branch:
            return [Venue(id=self.cfg.watch.cinema_id, name=self.cfg.watch.cinema_name)]
        try:
            names = {v["id"]: v["name"] for v in self.all_venues()}
        except Exception as exc:
            logger.warning("Branch list unavailable (%s)", exc)
            names = {}
        default_id = self.default_venue_ids()[0]
        out = []
        for vid in ids:
            if vid == default_id and not names.get(vid):
                name = self.cfg.watch.cinema_name
            else:
                name = f"Star Cineplex {names.get(vid, vid)}"
            out.append(Venue(id=vid, name=name))
        return out

    def catalog(self) -> list[MovieListing]:
        if hasattr(self.source, "catalog"):
            return self.source.catalog()  # type: ignore[attr-defined]
        return self.source.movies()

    # ----------------------------------------------------------------- fetching
    def _date_allowed(self, date: str) -> bool:
        return self.cfg.watch.wildcard_first_available or date in self.cfg.watch.dates

    def _fetch_groups(self, target: WatchTarget, venues: list[Venue]) -> tuple[dict[str, ShowGroup], set[str]]:
        """Current open shows of `target`, grouped per (branch, date).

        Returns (groups, keys_to_skip). Raises if nothing at all could be fetched.
        """
        by_id = {v.id: v for v in venues}
        groups: dict[str, ShowGroup] = {}

        def add(show: Showtime, venue: Venue, date: str) -> None:
            key = _group_key(target, venue, date)
            groups.setdefault(key, ShowGroup(key=key, target=target, venue=venue, date=date)).shows.append(show)

        if self.multi_branch:
            ids = [target.movie_cfg.site_movie_id] if target.movie_cfg.site_movie_id else [
                m.movie_id for m in self.catalog() if m.movie_id and matches_movie(m.title, target.movie_cfg, m.movie_id)
            ]
            for mid in ids:
                for show in self.source.movie_shows(mid, list(by_id)):  # type: ignore[attr-defined]
                    venue = by_id.get(show.cinema_id)
                    if venue and self._date_allowed(show.date):
                        add(show, venue, show.date)
            for g in groups.values():
                g.shows = _sorted_shows(g.shows)
            return groups, set()

        # Single-cinema sources (generic JSON / Playwright / mock): per-date queries.
        venue = venues[0]
        dates = list(dict.fromkeys(self.cfg.watch.dates))
        movie_id = target.movie_cfg.site_movie_id
        if self.cfg.watch.wildcard_first_available:
            try:
                listings = self.source.movies()
            except Exception as exc:
                logger.warning("Skipping wildcard date lookup (%s)", exc)
                listings = []
            for m in listings:
                if matches_movie(m.title, target.movie_cfg, m.movie_id):
                    movie_id = movie_id or m.movie_id
                    dates += [d for d in m.available_dates if d not in dates]

        failed: set[str] = set()
        seen: set[str] = set()
        last_exc: Optional[Exception] = None
        for d in dates:
            try:
                shows = self.source.showtimes(cinema_id=venue.id, date=d, movie_id=movie_id)
            except Exception as exc:
                logger.error("Failed fetching showtimes for (%s, %s): %s", venue.id, d, exc)
                failed.add(_group_key(target, venue, d))
                last_exc = exc
                continue
            for show in shows:
                show_date = show.date or d
                if show.show_id in seen or not matches_movie(show.title, target.movie_cfg, show.movie_id):
                    continue
                if self._date_allowed(show_date):
                    seen.add(show.show_id)
                    add(show, venue, show_date)
        if dates and len(failed) == len(dates) and last_exc is not None:
            raise last_exc
        for g in groups.values():
            g.shows = _sorted_shows(g.shows)
        return groups, failed

    # ------------------------------------------------------------------- scoring
    def _evaluate_best_seats(
        self,
        showtimes: list[Showtime],
    ) -> tuple[Optional[Showtime], Optional[SeatRecommendation], str]:
        """Fetch and score seat plans for matching showtimes, returning the top pick."""
        if not showtimes:
            return None, None, "unavailable"

        if not self.cfg.endpoints.seat_map_public:
            return showtimes[0], None, "private"

        best_show: Optional[Showtime] = None
        best_rec: Optional[SeatRecommendation] = None
        saw_private = False
        saw_valid_map = False

        for show in showtimes:
            try:
                plan = self.source.seat_plan(
                    show_id=show.show_id,
                    cinema_id=show.cinema_id,
                    date=show.date,
                )
                saw_valid_map = True
            except SeatMapAuthRequiredError:
                saw_private = True
                break
            except Exception as exc:
                logger.warning("Seat plan fetch failed for show %s: %s", show.show_id, exc)
                continue

            rec = recommend_seats(plan, self.cfg.seats)
            if rec is not None:
                if best_rec is None or rec.best.score > best_rec.best.score:
                    best_rec = rec
                    best_show = show

        if best_rec is not None and best_show is not None:
            return best_show, best_rec, "ok"
        if saw_private:
            return showtimes[0], None, "private"
        if saw_valid_map:
            return showtimes[0], None, "no_group"
        return showtimes[0], None, "unavailable"

    # ------------------------------------------------------------------- cycle
    def run_once(self) -> list[DiffEvent]:
        """One poll cycle across every watched movie at every selected branch."""
        state = load_state(self.cfg.watch.state_file)
        self._apply_settings(state)
        targets = self.targets(state)
        try:
            venues = self.venues(state)
        except Exception as exc:
            logger.error("Could not resolve branches: %s", exc)
            self.last_cycle_ok, self.last_cycle_error = False, str(exc)
            self.last_check_at = datetime.now(timezone.utc)
            return []
        venue_by_id = {v.id: v for v in venues}

        groups: dict[str, ShowGroup] = {}
        skip: set[str] = set()
        failed_targets: set[str] = set()
        errors: list[str] = []
        for t in targets:
            try:
                found, failed_keys = self._fetch_groups(t, venues)
            except Exception as exc:
                logger.error("Failed fetching shows for %s: %s", t.title, exc)
                failed_targets.add(t.key)
                errors.append(str(exc))
                continue
            groups.update(found)
            skip |= failed_keys
            # Keys seen before that have no shows now: diff them to empty (shows ended/cancelled).
            for key in state.get("snapshots", {}):
                parts = key.rsplit("|", 2)
                if len(parts) == 3 and parts[0] == t.key and key not in found and key not in failed_keys:
                    venue = venue_by_id.get(parts[1])
                    if venue is not None:
                        groups[key] = ShowGroup(key=key, target=t, venue=venue, date=parts[2])

        self.last_cycle_ok = not targets or len(failed_targets) < len(targets)
        self.last_cycle_error = "" if self.last_cycle_ok else (errors[-1] if errors else "")
        self.last_check_at = datetime.now(timezone.utc)
        self.last_targets, self.last_venues = targets, venues
        # Keep the previous snapshot for movies whose fetch failed this time.
        kept = {k: g for k, g in self.last_groups.items() if g.target.key in failed_targets}
        self.last_groups = {**kept, **{k: g for k, g in groups.items() if k not in skip and g.shows}}

        events: list[DiffEvent] = []
        state_dirty = False
        recheck = self._groups_due_for_recheck(state, groups, skip)

        def has_new_shows(key: str) -> bool:
            known = set(state.get("snapshots", {}).get(key, []))
            return any(s.show_id not in known for s in groups[key].shows)

        # New tickets first: their alerts must not wait for routine seat-map rechecks.
        for key in sorted(groups, key=lambda k: (not has_new_shows(k), k)):
            if key in skip:
                continue  # a failed fetch is NOT "zero shows": don't wipe the snapshot
            g = groups[key]
            if not self.cfg.watch.keep_watching_after_drop and key in state.get("alerted", {}):
                continue
            show_map = {s.show_id: s for s in g.shows}
            prev_ids = list(state.get("snapshots", {}).get(key, []))
            curr_ids = sorted(show_map)
            event_type, added_ids = diff_showtimes(state, key, curr_ids)
            if curr_ids != prev_ids:
                state_dirty = True
            if not curr_ids:
                state["snapshots"].pop(key, None)  # keep state small once a date is over
            if g.target.baseline:
                continue  # newly watched movie: what's already on sale is the baseline

            if event_type in ("DROP", "NEW_SHOWTIME"):
                new_shows = [show_map[sid] for sid in added_ids if sid in show_map]
                self._seat_checked_at[key] = time.monotonic()
                featured, rec, map_status = self._evaluate_best_seats(new_shows)
                if rec is not None:
                    # Record baseline without triggering a duplicate SEAT_IMPROVED later.
                    seat_improved(state, key, rec.best.score, self.cfg.seats.alert_if_better_by,
                                  block_label=rec.best.label, allow_initial_alert=False)
                event = self._event(g, event_type, tuple(new_shows), rec, featured, map_status)
                events.append(event)
                delivery = self._send(event)
                mark_alerted(state, key)
                record_delivery(state, event_type=event_type, watch_key=key, channels=delivery,
                                summary=rec.best.label if rec else map_status)
                state_dirty = True

            elif key in recheck:
                # Steady state: did cancellations open a clearly better block?
                self._seat_checked_at[key] = time.monotonic()
                prev_best = state.get("best_seat", {}).get(key)
                featured, rec, map_status = self._evaluate_best_seats(g.shows)
                if rec is not None:
                    improved = seat_improved(state, key, rec.best.score, self.cfg.seats.alert_if_better_by,
                                             block_label=rec.best.label, allow_initial_alert=False)
                    state_dirty = True
                    if improved:
                        event = self._event(g, "SEAT_IMPROVED", (featured,) if featured else tuple(g.shows),
                                            rec, featured, map_status, previous_best=prev_best)
                        events.append(event)
                        delivery = self._send(event)
                        mark_alerted(state, key)
                        record_delivery(state, event_type="SEAT_IMPROVED", watch_key=key, channels=delivery,
                                        summary=f"{rec.best.label} ({rec.best.score}/100)")

        # Baselines are recorded for movies fetched OK this cycle; clear their flag.
        done = {t.key for t in targets if t.baseline and t.key not in failed_targets}
        if done:
            settings = state.setdefault("settings", {})
            settings["watches"] = [
                {k: v for k, v in w.items() if k != "baseline"} if _watch_key(w) in done else w
                for w in self.watches(state)
            ]
            state_dirty = True

        if state_dirty:
            save_state(state, self.cfg.watch.state_file)
        return events

    def _groups_due_for_recheck(
        self, state: dict[str, Any], groups: dict[str, ShowGroup], skip: set[str]
    ) -> set[str]:
        """Known groups whose seat maps should be re-read this cycle, longest-waiting first."""
        self._seat_checked_at = {k: t for k, t in self._seat_checked_at.items() if k in groups}
        if not (self.cfg.watch.keep_watching_after_drop and self.cfg.endpoints.seat_map_public):
            return set()
        snapshots = state.get("snapshots", {})
        known = [k for k, g in groups.items() if g.shows and k not in skip and snapshots.get(k)]
        interval = self.cfg.watch.seat_recheck_seconds
        if interval <= 0:
            return set(known)
        now = time.monotonic()
        never = float("-inf")
        due = [k for k in known if now - self._seat_checked_at.get(k, never) >= interval]
        due.sort(key=lambda k: (self._seat_checked_at.get(k, never), k))
        chosen: set[str] = set()
        maps = 0
        for k in due:
            if chosen and maps + len(groups[k].shows) > MAX_SEAT_RECHECKS_PER_CYCLE:
                break
            chosen.add(k)
            maps += len(groups[k].shows)
        return chosen

    def _event(
        self,
        g: ShowGroup,
        event_type: str,
        shows: tuple[Showtime, ...],
        rec: Optional[SeatRecommendation],
        featured: Optional[Showtime],
        map_status: str,
        previous_best: Optional[float] = None,
    ) -> DiffEvent:
        return DiffEvent(
            event_type=event_type,
            watch_key=g.key,
            cinema_id=g.venue.id,
            date=g.date,
            showtimes=shows,
            all_open_showtimes=tuple(g.shows),
            recommendation=rec,
            featured_showtime=featured,
            seat_map_status=map_status,
            previous_best_score=previous_best,
            movie_title=g.target.title,
            cinema_name=g.venue.name,
        )

    def _apply_settings(self, state: dict[str, Any]) -> None:
        settings = state.get("settings") or {}
        self.cfg.seats.group_size = int(settings.get("group_size") or self._base_group_size)
        self.cfg.seats.preference = str(settings.get("preference") or self._base_preference)
        self.paused = bool(settings.get("paused"))

    def _send(self, event: DiffEvent) -> dict[str, Any]:
        if self.paused:
            logger.info("Alerts paused (/pause) — %s for %s %s not sent", event.event_type, event.movie_title, event.date)
            return {"muted": True}
        return self.dispatcher.dispatch(
            event=event,
            cinema_name=event.cinema_name or self.cfg.watch.cinema_name,
            group_size=self.cfg.seats.group_size,
            booking_url=self.cfg.endpoints.booking_url,
            escalate=True,
        )

    def live_seat_report(
        self, date: Optional[str] = None, movie: Optional[str] = None, max_shows: int = 8
    ) -> tuple[Optional[str], list[tuple[ShowGroup, Showtime, Optional[SeatRecommendation], str]]]:
        """Fetch seat maps now for open shows (filtered by movie text and/or date).

        Default date: the earliest date that has open shows after the movie filter.
        """
        groups = [g for g in self.last_groups.values() if g.shows]
        if movie:
            needle = movie.lower()
            groups = [g for g in groups if needle in g.target.title.lower()]
        if date is None and groups:
            date = min(g.date for g in groups)
        groups = sorted((g for g in groups if g.date == date), key=lambda g: (g.target.title, g.venue.name))
        report: list[tuple[ShowGroup, Showtime, Optional[SeatRecommendation], str]] = []
        for g in groups:
            for show in g.shows:
                if len(report) >= max_shows:
                    return date, report
                try:
                    plan = self.source.seat_plan(show_id=show.show_id, cinema_id=show.cinema_id, date=show.date)
                except SeatMapAuthRequiredError:
                    report.append((g, show, None, "private"))
                    continue
                except Exception as exc:
                    logger.warning("Seat plan fetch failed for show %s: %s", show.show_id, exc)
                    report.append((g, show, None, "unavailable"))
                    continue
                rec = recommend_seats(plan, self.cfg.seats)
                report.append((g, show, rec, "ok" if rec else "no_group"))
        return date, report


def _watch_key(w: dict[str, Any]) -> str:
    match = [str(k).lower() for k in (w.get("match") or []) if str(k).strip()]
    return str(w.get("movie_id") or (match[0] if match else "")).lower()


def _group_key(target: WatchTarget, venue: Venue, date: str) -> str:
    return f"{target.key}|{venue.id.lower()}|{date}"


def _sorted_shows(shows: Any) -> list[Showtime]:
    return sorted(shows, key=lambda s: str(s.raw.get("time") or s.time))


def _build_mock_source() -> DataSource:
    from tests.fixtures import MockCineplexClient

    return MockCineplexClient()


def _build_source(cfg: AppConfig, mock: bool = False) -> DataSource:
    if mock:
        return _build_mock_source()
    if cfg.endpoints.provider == "kichole":
        return KicholeCineplexClient(
            endpoints=cfg.endpoints,
            movie_cfg=cfg.movie,
            cinema_id=cfg.watch.cinema_id,
            request_delay_seconds=cfg.watch.request_delay_seconds,
        )
    return HybridCineplexSource(cfg)


def _build_bot(
    cfg: AppConfig,
    engine: WatcherEngine,
    dispatcher: AlertDispatcher,
    health: "HealthMonitor",
    args: argparse.Namespace,
) -> Optional[TelegramBot]:
    a = cfg.alerts
    if args.once or args.dry_run or not (a.telegram and a.telegram_commands):
        return None
    if not (a.telegram_bot_token and a.telegram_chat_id):
        return None
    bot = TelegramBot(engine, dispatcher, health)
    bot.setup()
    logger.info("Telegram bot commands enabled (/status /shows /seats /stop /pause /resume /group /pref)")
    return bot


def _test_alert_url(cfg: AppConfig) -> str:
    """Seat-selection page of the next live show at the venue, so the test proves the deep link."""
    if cfg.endpoints.provider != "kichole":
        return cfg.endpoints.booking_url
    from datetime import timedelta

    from src.kichole_client import DHAKA_TZ

    client = KicholeCineplexClient(cfg.endpoints, cfg.movie, cfg.watch.cinema_id, request_delay_seconds=0.3)
    try:
        today = datetime.now(DHAKA_TZ).date()
        for offset in (0, 1):
            d = (today + timedelta(days=offset)).isoformat()
            shows = client.showtimes(cfg.watch.cinema_id, d)
            if shows and shows[-1].booking_url:
                # Latest show of the day: least likely to have closed for online sales.
                logger.info("Test alert links to %s %s (%s)", d, shows[-1].time, shows[-1].title)
                return shows[-1].booking_url
    except Exception as exc:
        logger.warning("Could not find a live show for the test link (%s)", exc)
    finally:
        client.close()
    return cfg.endpoints.booking_url


def _sibling_state_file(state_file: str, tag: str) -> str:
    """'state.json' -> 'state.mock.json' (same folder)."""
    base, dot, ext = state_file.rpartition(".")
    return f"{base}.{tag}.{ext}" if dot and "/" not in ext and "\\" not in ext else f"{state_file}.{tag}"


class HealthMonitor:
    """Alerts (once) when the watcher has been blind for N consecutive cycles, and on recovery.

    A watcher that quietly fails every cycle looks identical to "no tickets yet": this turns
    that silent failure into a phone notification.
    """

    def __init__(self, cfg: AppConfig, dispatcher: AlertDispatcher) -> None:
        self.threshold = cfg.watch.health_alert_after_failures
        self.cinema_name = cfg.watch.cinema_name
        self.poll_seconds = cfg.watch.poll_seconds
        self.dispatcher = dispatcher
        self.consecutive_failures = 0
        self.alerted = False

    def record(self, ok: bool, error: str = "") -> None:
        if self.threshold <= 0:
            return
        if ok:
            if self.alerted:
                self.dispatcher.send_health_alert(
                    "Doomsday watcher recovered",
                    f"✅ Watcher for {self.cinema_name} is fetching data again after "
                    f"{self.consecutive_failures} failed cycle(s).",
                )
            self.consecutive_failures = 0
            self.alerted = False
            return

        self.consecutive_failures += 1
        if self.consecutive_failures >= self.threshold and not self.alerted:
            minutes = self.consecutive_failures * self.poll_seconds / 60.0
            self.dispatcher.send_health_alert(
                "Doomsday watcher is BLIND",
                f"⚠️ Watcher for {self.cinema_name} has failed {self.consecutive_failures} cycles in a row "
                f"(~{minutes:.0f} min) and cannot see ticket drops.\n\nLast error: {error[:300]}\n\n"
                "Check the PC / internet, or open starcineplex.com manually.",
            )
            self.alerted = True


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Doomsday Watcher — Star Cineplex Chattogram ticket drop & seat scorer"
    )
    parser.add_argument("--config", default="config.yaml", help="Path to config.yaml")
    parser.add_argument("--env", default=".env", help="Path to .env file")
    parser.add_argument("--once", action="store_true", help="Run a single poll cycle and exit")
    parser.add_argument("--dry-run", action="store_true", help="Print alerts without sending Telegram/ntfy")
    parser.add_argument("--mock", action="store_true", help="Use realistic built-in Star Cineplex mock data")
    parser.add_argument(
        "--test-alert",
        action="store_true",
        help="Send a single urgent test alert to Telegram + ntfy and exit",
    )
    parser.add_argument(
        "--sniff",
        action="store_true",
        help="Launch visible Chromium to capture live Star Cineplex JSON endpoints",
    )
    parser.add_argument(
        "--max-runtime-minutes",
        type=float,
        default=0.0,
        help="Stop the loop cleanly after N minutes (for GitHub Actions' 6-hour job limit). 0 = no limit",
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="Enable debug logging")
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    cfg = load_config(args.config, args.env)

    if args.sniff:
        sniff_endpoints(start_url=cfg.endpoints.booking_url)
        return 0

    dispatcher = AlertDispatcher(cfg.alerts, dry_run=args.dry_run)

    if args.test_alert:
        try:
            res = dispatcher.send_test_alert(cfg.watch.cinema_name, _test_alert_url(cfg))
            logger.info("Test alert results: %s", res)
            return 0
        finally:
            dispatcher.close()

    if args.mock:
        # Keep fake show ids out of the real state file.
        cfg.watch.state_file = _sibling_state_file(cfg.watch.state_file, "mock")
    elif args.dry_run:
        # A dry run that "sees" a drop must not make the real watcher think it already alerted.
        cfg.watch.state_file = _sibling_state_file(cfg.watch.state_file, "dryrun")

    source = _build_source(cfg, mock=args.mock)
    engine = WatcherEngine(cfg, source, dispatcher)
    health = HealthMonitor(cfg, dispatcher)
    bot = _build_bot(cfg, engine, dispatcher, health, args)

    stop_requested = False

    def _handle_signal(signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        logger.info("Signal %s received — shutting down cleanly...", signum)
        stop_requested = True

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    try:
        if args.once:
            events = engine.run_once()
            logger.info("Single cycle complete — %d alert event(s) triggered", len(events))
            if not engine.last_cycle_ok:
                logger.error("Cycle FAILED: no showtime data could be fetched (%s)", engine.last_cycle_error)
                return 1
            return 0

        logger.info(
            "Starting Doomsday Watcher for %s (poll=%ss, dates=%s, wildcard=%s, playwright_fallback=%s)",
            cfg.watch.cinema_name,
            cfg.watch.poll_seconds,
            cfg.watch.dates,
            cfg.watch.wildcard_first_available,
            cfg.playwright.enabled,
        )

        deadline = (
            time.monotonic() + args.max_runtime_minutes * 60.0 if args.max_runtime_minutes > 0 else None
        )
        hit_runtime_limit = False

        while not stop_requested:
            if engine.is_past_watch_until():
                logger.info("Reached watch_until (%s) — stopping watcher.", cfg.watch.watch_until)
                break
            if deadline is not None and time.monotonic() >= deadline:
                logger.info("Reached --max-runtime-minutes=%s — handing over to the next run.", args.max_runtime_minutes)
                hit_runtime_limit = True
                break

            cycle_start = time.monotonic()
            try:
                events = engine.run_once()
                if not engine.last_cycle_ok:
                    logger.error("Cycle failed — no showtime data fetched: %s", engine.last_cycle_error)
                elif events:
                    logger.info("Cycle emitted %d alert(s): %s", len(events), [e.event_type for e in events])
                else:
                    logger.info("Cycle complete — no new drops or seat improvements.")
                health.record(engine.last_cycle_ok, engine.last_cycle_error)
            except Exception as exc:
                logger.exception("Unhandled error in poll cycle (will retry next cycle)")
                health.record(False, repr(exc))

            if stop_requested:
                break

            elapsed = time.monotonic() - cycle_start
            sleep_for = max(1.0, cfg.watch.poll_seconds - elapsed)
            # Wake quickly on Ctrl+C instead of blocking for 60s
            end_sleep = time.monotonic() + sleep_for
            if deadline is not None:
                end_sleep = min(end_sleep, deadline)
            while not stop_requested and time.monotonic() < end_sleep:
                remaining = end_sleep - time.monotonic()
                if bot is not None and remaining >= 1.0:
                    # Long-poll Telegram while waiting: commands are answered within seconds.
                    bot.poll(min(5.0, remaining))
                else:
                    time.sleep(max(0.0, min(0.5, remaining)))

        if hit_runtime_limit and not stop_requested:
            # Let a running alarm escalation (t+3/6/9 min) finish instead of cutting it off.
            budget = cfg.alerts.escalate_after_minutes * 60.0 * cfg.alerts.max_escalations + 30.0
            dispatcher.wait_for_escalations(timeout=budget)
        return 0
    finally:
        source.close()
        dispatcher.close()


if __name__ == "__main__":
    sys.exit(main())
