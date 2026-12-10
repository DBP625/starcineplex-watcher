"""Doomsday Watcher — Main 60s polling loop and CLI entrypoint."""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Optional, Protocol

from src.api_client import (
    CineplexAPI,
    CineplexAPIError,
    SeatMapAuthRequiredError,
    matches_movie,
)
from src.config_loader import AppConfig, load_config
from src.kichole_client import KicholeCineplexClient
from src.telegram_bot import TelegramBot
from src.differ import (
    diff_showtimes,
    load as load_state,
    make_watch_key,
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


class WatcherEngine:
    """Orchestrates one or many poll cycles: fetch -> filter -> score -> diff -> alert."""

    def __init__(
        self,
        cfg: AppConfig,
        source: DataSource,
        dispatcher: AlertDispatcher,
    ) -> None:
        self.cfg = cfg
        self.source = source
        self.dispatcher = dispatcher
        # False when every showtime fetch in the last cycle failed (site down, API changed, ...).
        self.last_cycle_ok = True
        self.last_cycle_error = ""
        # Snapshot of the last cycle for the Telegram bot (/status, /shows, /seats).
        self.last_check_at: Optional[datetime] = None
        self.last_dates: list[str] = []
        self.last_shows: dict[str, list[Showtime]] = {}
        # Seat settings from config.yaml; /group and /pref override them via state["settings"].
        self._base_group_size = cfg.seats.group_size
        self._base_preference = cfg.seats.preference
        self.paused = False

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

    def _collect_dates(self) -> tuple[list[str], Optional[str]]:
        dates = list(dict.fromkeys(self.cfg.watch.dates))
        discovered_movie_id = self.cfg.movie.site_movie_id

        if self.cfg.watch.wildcard_first_available:
            try:
                listings = self.source.movies()
            except Exception as exc:
                logger.warning("Skipping movie wildcard date lookup (%s)", exc)
                listings = []
            for m in listings:
                if matches_movie(m.title, self.cfg.movie, m.movie_id):
                    if not discovered_movie_id and m.movie_id:
                        discovered_movie_id = m.movie_id
                    for d in m.available_dates:
                        if d not in dates:
                            dates.append(d)
        return dates, discovered_movie_id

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

    def run_once(self) -> list[DiffEvent]:
        """Execute a single poll cycle across configured + wildcard dates."""
        state = load_state(self.cfg.watch.state_file)
        self._apply_settings(state)
        dates, movie_id = self._collect_dates()
        cinema_id = self.cfg.watch.cinema_id

        # Collect matching showtimes grouped by actual show date (supports wildcard date responses)
        grouped: dict[str, dict[str, Showtime]] = defaultdict(dict)
        failed_dates: set[str] = set()
        for d in dates:
            try:
                shows = self.source.showtimes(cinema_id=cinema_id, date=d, movie_id=movie_id)
            except Exception as exc:
                logger.error("Failed fetching showtimes for (%s, %s): %s", cinema_id, d, exc)
                failed_dates.add(d)
                self.last_cycle_error = str(exc)
                continue

            for show in shows:
                if not matches_movie(show.title, self.cfg.movie, show.movie_id):
                    continue
                target_date = show.date or d
                if not self.cfg.watch.wildcard_first_available and target_date not in self.cfg.watch.dates:
                    continue
                grouped[target_date][show.show_id] = show

        self.last_cycle_ok = not dates or len(failed_dates) < len(dates)
        if self.last_cycle_ok:
            self.last_cycle_error = ""
        self.last_check_at = datetime.now(timezone.utc)
        self.last_dates = list(dates)
        shows_now = {d: _sorted_shows(m.values()) for d, m in grouped.items()}
        # Keep the previous list for dates whose fetch failed this time.
        self.last_shows = {
            d: shows_now.get(d, []) if d not in failed_dates else self.last_shows.get(d, [])
            for d in set(dates) | set(shows_now)
        }

        events: list[DiffEvent] = []
        state_dirty = False

        # Ensure dates with empty snapshots are still processed cleanly.
        # A failed fetch is NOT "zero shows": skip it so the snapshot isn't wiped.
        all_dates = sorted((set(dates) | set(grouped.keys())) - failed_dates)
        for d in all_dates:
            show_map = grouped.get(d, {})
            shows_for_date = list(show_map.values())
            watch_key = make_watch_key(cinema_id, d)

            # Respect keep_watching_after_drop=False if already alerted on this key
            if not self.cfg.watch.keep_watching_after_drop and watch_key in state.get("alerted", {}):
                continue

            prev_ids = list(state.get("snapshots", {}).get(watch_key, []))
            curr_ids = sorted(show_map.keys())
            event_type, added_ids = diff_showtimes(state, watch_key, curr_ids)
            if curr_ids != prev_ids:
                state_dirty = True

            if event_type in ("DROP", "NEW_SHOWTIME"):
                target_shows = [show_map[sid] for sid in added_ids if sid in show_map]
                featured, rec, map_status = self._evaluate_best_seats(target_shows)
                if rec is not None:
                    # Record baseline/improved best score without triggering duplicate SEAT_IMPROVED
                    seat_improved(
                        state,
                        watch_key,
                        rec.best.score,
                        self.cfg.seats.alert_if_better_by,
                        block_label=rec.best.label,
                        allow_initial_alert=False,
                    )
                event = DiffEvent(
                    event_type=event_type,
                    watch_key=watch_key,
                    cinema_id=cinema_id,
                    date=d,
                    showtimes=tuple(target_shows),
                    all_open_showtimes=tuple(shows_for_date),
                    recommendation=rec,
                    featured_showtime=featured,
                    seat_map_status=map_status,
                )
                events.append(event)
                delivery = self._send(event)
                mark_alerted(state, watch_key)
                record_delivery(
                    state,
                    event_type=event_type,
                    watch_key=watch_key,
                    channels=delivery,
                    summary=rec.best.label if rec else map_status,
                )
                state_dirty = True

            elif shows_for_date and self.cfg.watch.keep_watching_after_drop and self.cfg.endpoints.seat_map_public:
                # Steady-state poll: check if cancellations opened a significantly better 3-seat block
                prev_best = state.get("best_seat", {}).get(watch_key)
                featured, rec, map_status = self._evaluate_best_seats(shows_for_date)
                if rec is not None:
                    improved = seat_improved(
                        state,
                        watch_key,
                        rec.best.score,
                        self.cfg.seats.alert_if_better_by,
                        block_label=rec.best.label,
                        allow_initial_alert=False,
                    )
                    state_dirty = True
                    if improved:
                        event = DiffEvent(
                            event_type="SEAT_IMPROVED",
                            watch_key=watch_key,
                            cinema_id=cinema_id,
                            date=d,
                            showtimes=(featured,) if featured else tuple(shows_for_date),
                            all_open_showtimes=tuple(shows_for_date),
                            recommendation=rec,
                            featured_showtime=featured,
                            seat_map_status=map_status,
                            previous_best_score=prev_best,
                        )
                        events.append(event)
                        delivery = self._send(event)
                        mark_alerted(state, watch_key)
                        record_delivery(
                            state,
                            event_type="SEAT_IMPROVED",
                            watch_key=watch_key,
                            channels=delivery,
                            summary=f"{rec.best.label} ({rec.best.score}/100)",
                        )

        if state_dirty:
            save_state(state, self.cfg.watch.state_file)
        return events

    def _apply_settings(self, state: dict[str, Any]) -> None:
        settings = state.get("settings") or {}
        self.cfg.seats.group_size = int(settings.get("group_size") or self._base_group_size)
        self.cfg.seats.preference = str(settings.get("preference") or self._base_preference)
        self.paused = bool(settings.get("paused"))

    def _send(self, event: DiffEvent) -> dict[str, Any]:
        if self.paused:
            logger.info("Alerts paused (/pause) — %s for %s not sent", event.event_type, event.date)
            return {"muted": True}
        return self.dispatcher.dispatch(
            event=event,
            cinema_name=self.cfg.watch.cinema_name,
            group_size=self.cfg.seats.group_size,
            booking_url=self.cfg.endpoints.booking_url,
            escalate=True,
        )

    def live_seat_report(
        self, date: Optional[str] = None, max_shows: int = 8
    ) -> tuple[Optional[str], list[tuple[Showtime, Optional[SeatRecommendation], str]]]:
        """Fetch seat maps now for open shows on `date` (default: earliest date with shows)."""
        if date is None:
            date = next((d for d in sorted(self.last_shows) if self.last_shows[d]), None)
        shows = self.last_shows.get(date or "", [])[:max_shows]
        report: list[tuple[Showtime, Optional[SeatRecommendation], str]] = []
        for show in shows:
            try:
                plan = self.source.seat_plan(show_id=show.show_id, cinema_id=show.cinema_id, date=show.date)
            except SeatMapAuthRequiredError:
                report.append((show, None, "private"))
                continue
            except Exception as exc:
                logger.warning("Seat plan fetch failed for show %s: %s", show.show_id, exc)
                report.append((show, None, "unavailable"))
                continue
            rec = recommend_seats(plan, self.cfg.seats)
            report.append((show, rec, "ok" if rec else "no_group"))
        return date, report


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
