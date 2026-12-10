"""Playwright fallback adapter and interactive endpoint sniffer for Star Cineplex."""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from src.api_client import (
    DEFAULT_HEADERS,
    SeatMapAuthRequiredError,
    normalise_movies,
    normalise_seats,
    normalise_shows,
)
from src.config_loader import EndpointsConfig, PlaywrightConfig
from src.models import MovieListing, Seat, SeatPlan, Showtime

logger = logging.getLogger(__name__)

TIME_RE = re.compile(r"\b(1[0-2]|0?[1-9]):[0-5]\d\s*(?:AM|PM|am|pm)\b")
SEAT_TEXT_RE = re.compile(r"^([A-Za-z]{1,2})\s*-?\s*(\d{1,2})$")


class PlaywrightFallbackError(RuntimeError):
    """Raised when the Playwright fallback cannot load or parse the site."""


class PlaywrightCineplexClient:
    """Headless Chromium fallback that intercepts XHR JSON first, then falls back to DOM scraping."""

    def __init__(
        self,
        endpoints: EndpointsConfig,
        pw_config: PlaywrightConfig,
        cinema_match: Optional[list[str]] = None,
    ) -> None:
        self.ep = endpoints
        self.pw_cfg = pw_config
        self.cinema_match = [c.lower() for c in (cinema_match or ["chattogram", "chittagong", "bali arcade"])]
        self._playwright: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._captured_json: list[tuple[str, Any]] = []

    def __enter__(self) -> "PlaywrightCineplexClient":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def _ensure_browser(self) -> Any:
        if self._context is not None:
            return self._context
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise PlaywrightFallbackError(
                "playwright package is not installed. Run: pip install playwright && playwright install chromium"
            ) from exc

        try:
            self._playwright = sync_playwright().start()
            self._browser = self._playwright.chromium.launch(headless=self.pw_cfg.headless)
            self._context = self._browser.new_context(
                user_agent=DEFAULT_HEADERS["User-Agent"],
                viewport={"width": 1366, "height": 900},
                extra_http_headers=self.ep.extra_headers or None,
            )
            return self._context
        except Exception as exc:
            self.close()
            raise PlaywrightFallbackError(
                f"Failed to launch Chromium via Playwright ({exc}). "
                "If binaries are missing, run: playwright install chromium"
            ) from exc

    def close(self) -> None:
        for obj in (self._context, self._browser, self._playwright):
            if obj is not None:
                try:
                    obj.close() if hasattr(obj, "close") else obj.stop()
                except Exception:
                    pass
        self._context = None
        self._browser = None
        self._playwright = None

    def _open_and_capture(self, url: str) -> tuple[Any, list[tuple[str, Any]]]:
        """Navigate to a URL while capturing any JSON XHR/Fetch responses."""
        ctx = self._ensure_browser()
        page = ctx.new_page()
        captured: list[tuple[str, Any]] = []

        def _on_response(resp: Any) -> None:
            try:
                ct = (resp.headers.get("content-type") or "").lower()
                if "json" not in ct or resp.status >= 400:
                    return
                body = resp.json()
                captured.append((resp.url, body))
            except Exception:
                pass

        page.on("response", _on_response)
        page.goto(url, wait_until="domcontentloaded", timeout=self.pw_cfg.timeout_ms)
        if self.pw_cfg.wait_after_load_ms > 0:
            page.wait_for_timeout(self.pw_cfg.wait_after_load_ms)
        return page, captured

    def _try_select_cinema(self, page: Any) -> None:
        """Best-effort selection of Chattogram / Bali Arcade branch in dropdowns or tabs."""
        selector = self.pw_cfg.selectors.get(
            "cinema_select",
            "select[name*='branch'], select[name*='cinema'], select[name*='theater'], [data-branch]",
        )
        try:
            selects = page.locator("select")
            for idx in range(min(selects.count(), 6)):
                sel = selects.nth(idx)
                options = sel.locator("option").all_inner_texts()
                for opt in options:
                    if any(kw in opt.lower() for kw in self.cinema_match):
                        sel.select_option(label=opt)
                        page.wait_for_timeout(1200)
                        return
        except Exception:
            pass

        try:
            for kw in self.cinema_match:
                btn = page.get_by_text(re.compile(re.escape(kw), re.IGNORECASE)).first
                if btn.count() > 0 and btn.is_visible():
                    btn.click(timeout=2000)
                    page.wait_for_timeout(1200)
                    return
        except Exception:
            logger.debug("No clickable cinema selector matched (%s)", selector)

    def movies(self) -> list[MovieListing]:
        page = None
        try:
            page, captured = self._open_and_capture(self.ep.showtime_page_url)
            self._captured_json = captured
            for _, payload in captured:
                parsed = normalise_movies(payload)
                if parsed:
                    return parsed

            # DOM fallback
            card_sel = self.pw_cfg.selectors.get(
                "movie_cards", "[data-movie], .movie-card, .movie-item, .film-item, article"
            )
            listings: list[MovieListing] = []
            seen: set[str] = set()
            cards = page.locator(card_sel)
            for i in range(min(cards.count(), 80)):
                card = cards.nth(i)
                text = (card.inner_text() or "").strip()
                first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
                if first_line and first_line.lower() not in seen:
                    seen.add(first_line.lower())
                    listings.append(MovieListing(title=first_line))
            return listings
        except Exception as exc:
            raise PlaywrightFallbackError(f"Playwright movies() failed: {exc}") from exc
        finally:
            if page is not None:
                page.close()

    def showtimes(self, cinema_id: str, date: str, movie_id: Optional[str] = None) -> list[Showtime]:
        page = None
        try:
            target_url = self.ep.showtime_page_url or self.ep.booking_url
            page, captured = self._open_and_capture(target_url)
            self._try_select_cinema(page)

            # Best-effort click on date button/tab if present
            try:
                date_el = page.locator(f"[data-date='{date}']").first
                if date_el.count() > 0 and date_el.is_visible():
                    date_el.click(timeout=2000)
                    page.wait_for_timeout(1200)
            except Exception:
                pass

            # 1) Prefer any intercepted XHR JSON responses containing showtimes
            for resp_url, payload in captured:
                shows = normalise_shows(
                    payload,
                    cinema_id=cinema_id,
                    default_date=date,
                    default_booking_url=self.ep.booking_url,
                )
                if shows:
                    logger.info("Playwright intercepted %d showtimes from %s", len(shows), resp_url)
                    return shows

            # 2) DOM fallback extraction
            return _extract_showtimes_from_dom(page, cinema_id, date, self.ep.booking_url, self.pw_cfg.selectors)
        except Exception as exc:
            raise PlaywrightFallbackError(f"Playwright showtimes() failed: {exc}") from exc
        finally:
            if page is not None:
                page.close()

    def seat_plan(self, show_id: str, cinema_id: str = "", date: str = "", booking_url: Optional[str] = None) -> SeatPlan:
        if not self.ep.seat_map_public:
            raise SeatMapAuthRequiredError("endpoints.seat_map_public is false")

        url = booking_url or self.ep.booking_url
        page = None
        try:
            page, captured = self._open_and_capture(url)
            current_url = (page.url or "").lower()
            if "login" in current_url or "signin" in current_url:
                raise SeatMapAuthRequiredError(f"Booking URL redirected to login: {page.url}")

            for _, payload in captured:
                plan = normalise_seats(payload, show_id=show_id)
                if plan.seats:
                    return plan

            return _extract_seats_from_dom(page, show_id, self.pw_cfg.selectors)
        except SeatMapAuthRequiredError:
            raise
        except Exception as exc:
            raise PlaywrightFallbackError(f"Playwright seat_plan() failed: {exc}") from exc
        finally:
            if page is not None:
                page.close()


def _extract_showtimes_from_dom(
    page: Any,
    cinema_id: str,
    date: str,
    booking_url: str,
    selectors: dict[str, str],
) -> list[Showtime]:
    show_sel = selectors.get(
        "showtime_items",
        "[data-showtime], [data-show-id], .showtime-btn, .show-time, a[href*='seat'], button[class*='time']",
    )
    items = page.locator(show_sel)
    results: list[Showtime] = []
    seen: set[str] = set()

    for idx in range(min(items.count(), 150)):
        el = items.nth(idx)
        text = (el.inner_text() or "").strip()
        time_match = TIME_RE.search(text)
        show_time = time_match.group(0).upper() if time_match else text[:32]
        sid = (
            el.get_attribute("data-show-id")
            or el.get_attribute("data-showtime-id")
            or el.get_attribute("data-id")
            or f"dom-{cinema_id}-{date}-{idx}-{show_time}"
        )
        if sid in seen:
            continue
        seen.add(sid)

        title = (
            el.get_attribute("data-movie")
            or el.get_attribute("data-title")
            or _find_nearest_heading(el)
            or ""
        ).strip()
        hall = (el.get_attribute("data-hall") or el.get_attribute("data-screen") or "").strip()
        href = el.get_attribute("href")
        full_url = href if href and href.startswith("http") else booking_url

        if show_time or title:
            results.append(
                Showtime(
                    show_id=str(sid),
                    title=title,
                    cinema_id=cinema_id,
                    date=date,
                    time=show_time,
                    hall=hall,
                    booking_url=full_url,
                )
            )
    return results


def _find_nearest_heading(el: Any) -> str:
    try:
        return str(
            el.evaluate(
                """(node) => {
                    let cur = node.parentElement;
                    for (let i = 0; i < 6 && cur; i++) {
                        const h = cur.querySelector('h1, h2, h3, h4, .movie-title, .title');
                        if (h && h.innerText && h.innerText.trim()) return h.innerText.trim();
                        cur = cur.parentElement;
                    }
                    return '';
                }"""
            )
            or ""
        )
    except Exception:
        return ""


def _extract_seats_from_dom(page: Any, show_id: str, selectors: dict[str, str]) -> SeatPlan:
    seat_sel = selectors.get("seat_items", "[data-seat], [data-seat-id], .seat, .seat-item")
    els = page.locator(seat_sel)
    seats: list[Seat] = []
    row_order: list[str] = []
    seen: set[str] = set()

    for idx in range(min(els.count(), 1200)):
        el = els.nth(idx)
        label = (
            el.get_attribute("data-seat-id")
            or el.get_attribute("data-seat")
            or el.get_attribute("title")
            or (el.inner_text() or "").strip()
        )
        if not label:
            continue
        m = SEAT_TEXT_RE.match(label.strip())
        if not m:
            continue
        row, col = m.group(1).upper(), int(m.group(2))
        seat_id = f"{row}{col}"
        if seat_id in seen:
            continue
        seen.add(seat_id)

        classes = (el.get_attribute("class") or "").lower()
        status_attr = (el.get_attribute("data-status") or "").lower()
        disabled = el.get_attribute("disabled") is not None
        booked = disabled or any(
            tok in classes or tok in status_attr
            for tok in ("booked", "sold", "unavailable", "occupied", "blocked", "reserved", "disabled")
        )
        seats.append(Seat(row=row, col=col, seat_id=seat_id, available=not booked))
        if row not in row_order:
            row_order.append(row)

    cols = [s.col for s in seats]
    return SeatPlan(
        show_id=show_id,
        seats=tuple(seats),
        row_order=tuple(row_order),
        min_col=min(cols) if cols else None,
        max_col=max(cols) if cols else None,
    )


def sniff_endpoints(
    start_url: str = "https://ticket.cineplexbd.com/",
    output_path: str | Path = "logs/captured_endpoints.json",
) -> dict[str, Any]:
    """Open a visible browser so the user can click through Star Cineplex while recording JSON endpoints."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise PlaywrightFallbackError(
            "playwright is required for --sniff. Run: pip install playwright && playwright install chromium"
        ) from exc

    records: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    print(f"\n[SNIFF] Launching Chromium at {start_url}")
    print("[SNIFF] Click through: Movie -> Chattogram (Bali Arcade) -> Date -> Showtime -> Seat Map.")
    print("[SNIFF] Close the browser window when done to save captured JSON endpoints.\n")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context(viewport={"width": 1366, "height": 900})
        page = context.new_page()

        def _on_response(resp: Any) -> None:
            try:
                ct = (resp.headers.get("content-type") or "").lower()
                if "json" not in ct:
                    return
                req = resp.request
                key = f"{req.method} {resp.url}"
                if key in seen_urls:
                    return
                seen_urls.add(key)

                body = resp.json()
                kind = _classify_endpoint(resp.url, body)
                preview = _compact_preview(body)
                record = {
                    "kind": kind,
                    "method": req.method,
                    "url": resp.url,
                    "status": resp.status,
                    "post_data": req.post_data,
                    "sample": preview,
                }
                records.append(record)
                print(f"  [{kind.upper():9s}] {req.method} {resp.url} (HTTP {resp.status})")
            except Exception:
                pass

        page.on("response", _on_response)
        page.goto(start_url, wait_until="domcontentloaded", timeout=30000)

        # Wait until user closes the browser window
        try:
            page.wait_for_event("close", timeout=0)
        except Exception:
            pass
        browser.close()

    report = {
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "start_url": start_url,
        "endpoints_found": records,
        "suggested_config": _suggest_config(records),
    }

    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\n[SNIFF] Saved {len(records)} JSON endpoints to {out}")
    return report


def _classify_endpoint(url: str, body: Any) -> str:
    low_url = url.lower()
    raw_snippet = json.dumps(body)[:1200].lower() if isinstance(body, (dict, list)) else ""
    if any(k in low_url or k in raw_snippet for k in ("seatplan", "seat-plan", "seat_plan", "rowname", "seatno")):
        return "seatplan"
    if any(k in low_url or k in raw_snippet for k in ("showtime", "show-time", "show_time", "schedule", "showid")):
        return "showtimes"
    if any(k in low_url or k in raw_snippet for k in ("movie", "film", "coming", "now-showing")):
        return "movies"
    return "other"


def _compact_preview(body: Any) -> Any:
    if isinstance(body, list):
        return body[:2]
    if isinstance(body, dict):
        out: dict[str, Any] = {}
        for k, v in list(body.items())[:10]:
            out[k] = v[:2] if isinstance(v, list) else v
        return out
    return str(body)[:200]


def _suggest_config(records: list[dict[str, Any]]) -> dict[str, str]:
    suggested: dict[str, str] = {}
    for kind in ("movies", "showtimes", "seatplan"):
        match = next((r for r in records if r["kind"] == kind), None)
        if match:
            suggested[kind] = match["url"]
    return suggested
