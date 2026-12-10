"""Telegram & ntfy alert formatting, delivery, and urgent escalation loop."""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime
from typing import Any, Optional

import requests

from src.config_loader import AlertsConfig
from src.models import DiffEvent, Showtime

logger = logging.getLogger(__name__)

SILENCE_CALLBACK = "silence"


def format_date_human(iso_date: str) -> str:
    """Convert '2026-12-18' -> 'Fri 18 Dec 2026'."""
    try:
        dt = datetime.strptime(iso_date.strip(), "%Y-%m-%d")
        return dt.strftime("%a %d %b %Y").replace(" 0", " ")
    except ValueError:
        return iso_date


def format_alert_title(event: DiffEvent, cinema_name: str, movie_label: str = "DOOMSDAY") -> str:
    cinema_upper = cinema_name.upper()
    if event.event_type == "DROP":
        return f"🚨 {movie_label} TICKETS LIVE — {cinema_upper}"
    if event.event_type == "NEW_SHOWTIME":
        return f"🆕 NEW {movie_label} SHOWTIME — {cinema_upper}"
    if event.event_type == "SEAT_IMPROVED":
        return f"⬆️ BETTER {movie_label} SEATS — {cinema_upper}"
    return f"🚨 {movie_label} ALERT — {cinema_upper}"


def format_alert_message(
    event: DiffEvent,
    cinema_name: str,
    group_size: int = 3,
    booking_url: str = "https://ticket.cineplexbd.com/",
    movie_label: str = "DOOMSDAY",
) -> tuple[str, str, str]:
    """Return (ascii_header_title, full_message_body, resolved_booking_url)."""
    banner = format_alert_title(event, cinema_name, movie_label=movie_label)
    # Latin-1 safe header for ntfy HTTP Title header
    ascii_title = banner.encode("ascii", "ignore").decode("ascii").strip(" -—")
    if not ascii_title:
        ascii_title = f"{movie_label} TICKETS LIVE - {cinema_name}"

    featured = event.featured_showtime or (event.showtimes[0] if event.showtimes else None)
    resolved_url = (featured.booking_url if featured and featured.booking_url else booking_url) or booking_url

    lines: list[str] = [banner, ""]
    lines.append(f"Date: {format_date_human(event.date)}")

    if featured:
        show_parts = [p for p in (featured.time, featured.hall) if p]
        lines.append(f"Showtime: {', '.join(show_parts) if show_parts else featured.show_id}")
    lines.append("")

    if event.recommendation is not None:
        best = event.recommendation.best
        score_int = int(round(best.score))
        lines.append(f"Best {group_size} together: {best.label}")
        if event.event_type == "SEAT_IMPROVED" and event.previous_best_score is not None:
            prev_int = int(round(event.previous_best_score))
            lines.append(f"Quality: {score_int}/100 (up from {prev_int}/100) — {best.reason}")
        else:
            lines.append(f"Quality: {score_int}/100 — {best.reason}")
        if event.recommendation.backups:
            backup_str = " | ".join(b.label for b in event.recommendation.backups)
            lines.append(f"Backups: {backup_str}")
    elif event.seat_map_status == "private":
        lines.append("Seats: Seat map requires login — open booking link directly")
    elif event.seat_map_status == "no_group":
        lines.append(f"Seats: No {group_size} contiguous seats found — check map for split seating")
    else:
        lines.append("Seats: Seat map unavailable — open booking link directly")

    other_shows = _other_showtimes(event.all_open_showtimes or event.showtimes, featured)
    if other_shows:
        times_str = ", ".join(s.time or s.show_id for s in other_shows)
        lines.append("")
        lines.append(f"Other showtimes open: {times_str}")

    return ascii_title, "\n".join(lines), resolved_url


def _other_showtimes(all_shows: tuple[Showtime, ...], featured: Optional[Showtime]) -> list[Showtime]:
    if not all_shows:
        return []
    featured_id = featured.show_id if featured else None
    others = [s for s in all_shows if s.show_id != featured_id]
    return others


def ntfy_alert(
    topic: str,
    title: str,
    body: str,
    url: Optional[str] = None,
    urgent: bool = True,
    server: str = "https://ntfy.sh",
    token: str = "",
    session: Optional[requests.Session] = None,
    timeout: int = 10,
    priority: Optional[str] = None,
    tags: str = "rotating_light,ticket",
) -> dict[str, Any]:
    """Send an urgent ntfy push notification capable of bypassing silent/DND mode."""
    if not topic:
        return {"sent": False, "reason": "ntfy_topic not configured"}

    safe_title = title.encode("latin-1", "ignore").decode("latin-1").strip() or "Doomsday Ticket Alert"
    headers = {
        "Title": safe_title,
        "Priority": priority or ("urgent" if urgent else "default"),
        "Tags": tags,
    }
    if url:
        headers["Click"] = url
        headers["Actions"] = f"view, Book now, {url}, clear=true"
    if token:
        headers["Authorization"] = f"Bearer {token}"

    endpoint = f"{server.rstrip('/')}/{topic.lstrip('/')}"
    client = session or requests
    resp = client.post(endpoint, data=body.encode("utf-8"), headers=headers, timeout=timeout)
    resp.raise_for_status()
    return {"sent": True, "status": resp.status_code, "endpoint": endpoint}


def telegram_alert(
    bot_token: str,
    chat_id: str,
    body: str,
    booking_url: Optional[str] = None,
    ack_callback_data: Optional[str] = None,
    session: Optional[requests.Session] = None,
    timeout: int = 10,
) -> dict[str, Any]:
    """Send a Telegram message with an inline [ Book now ] button."""
    if not bot_token or not chat_id:
        return {"sent": False, "reason": "TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID missing"}

    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": body,
        "disable_web_page_preview": True,
    }

    buttons: list[list[dict[str, str]]] = []
    if booking_url:
        buttons.append([{"text": "🎟️ Book now", "url": booking_url}])
    if ack_callback_data:
        buttons.append([{"text": "🔕 Silence Alarm", "callback_data": ack_callback_data}])
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}

    endpoint = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    client = session or requests
    resp = client.post(endpoint, json=payload, timeout=timeout)
    resp.raise_for_status()
    return {"sent": True, "status": resp.status_code}


class AlertDispatcher:
    """Dispatches Telegram + ntfy alerts and manages non-blocking urgent escalations."""

    def __init__(
        self,
        cfg: AlertsConfig,
        dry_run: bool = False,
        session: Optional[requests.Session] = None,
    ) -> None:
        self.cfg = cfg
        self.dry_run = dry_run
        self._owns_session = session is None
        self.session = session or requests.Session()
        self._stop_event = threading.Event()
        self._threads: list[threading.Thread] = []
        self._lock = threading.Lock()
        self._ack_event = threading.Event()

    def close(self) -> None:
        self.stop_all_escalations()
        if self._owns_session:
            self.session.close()

    def wait_for_escalations(self, timeout: float) -> None:
        """Block until running escalation threads finish (or `timeout` seconds pass)."""
        with self._lock:
            threads = [t for t in self._threads if t.is_alive()]
        if threads:
            logger.info("Waiting up to %.0fs for %d alarm escalation(s) to finish", timeout, len(threads))
        deadline = time.monotonic() + timeout
        for t in threads:
            t.join(timeout=max(0.0, deadline - time.monotonic()))

    def stop_all_escalations(self) -> None:
        self._stop_event.set()
        with self._lock:
            threads = list(self._threads)
        for t in threads:
            if t.is_alive():
                t.join(timeout=2.0)

    def dispatch(
        self,
        event: DiffEvent,
        cinema_name: str,
        group_size: int = 3,
        booking_url: str = "https://ticket.cineplexbd.com/",
        escalate: bool = True,
    ) -> dict[str, Any]:
        """Send immediate Telegram + ntfy alerts and spawn escalation repeats if urgent."""
        ascii_title, body, resolved_url = format_alert_message(
            event=event,
            cinema_name=event.cinema_name or cinema_name,
            group_size=group_size,
            booking_url=booking_url,
            movie_label=(event.movie_title or "DOOMSDAY").upper(),
        )

        if self.dry_run:
            print("\n" + "=" * 60)
            print("[DRY-RUN ALERT]")
            print(body)
            print(f"[ Book now ] -> {resolved_url}")
            print("=" * 60 + "\n")
            return {"dry_run": True, "title": ascii_title, "url": resolved_url}

        # A new alert must ring even if an earlier one was silenced.
        self._ack_event.clear()
        ack_token = SILENCE_CALLBACK if self.cfg.telegram_commands else None
        results: dict[str, Any] = {}

        if self.cfg.telegram:
            try:
                results["telegram"] = telegram_alert(
                    bot_token=self.cfg.telegram_bot_token,
                    chat_id=self.cfg.telegram_chat_id,
                    body=body,
                    booking_url=resolved_url,
                    ack_callback_data=ack_token,
                    session=self.session,
                )
            except Exception as exc:
                logger.error("Telegram alert failed: %s", exc)
                results["telegram"] = {"sent": False, "error": str(exc)}

        if self.cfg.ntfy_topic:
            try:
                results["ntfy"] = ntfy_alert(
                    topic=self.cfg.ntfy_topic,
                    title=ascii_title,
                    body=body,
                    url=resolved_url,
                    urgent=True,
                    server=self.cfg.ntfy_server,
                    token=self.cfg.ntfy_token,
                    session=self.session,
                )
            except Exception as exc:
                logger.error("ntfy alert failed: %s", exc)
                results["ntfy"] = {"sent": False, "error": str(exc)}

            if escalate and self.cfg.max_escalations > 1 and results.get("ntfy", {}).get("sent"):
                self._start_escalation(ascii_title, body, resolved_url, ack_token)

        return results

    def send_test_alert(self, cinema_name: str, booking_url: str) -> dict[str, Any]:
        """Fire a single non-escalating urgent test alert to verify Telegram & ntfy DND bypass."""
        title = f"TEST ALARM - {cinema_name}"
        body = (
            f"🔔 MOVIE WATCHER TEST ALERT — {cinema_name.upper()}\n\n"
            "If your phone was locked and on silent/DND and this alarm rang, "
            "your urgent alert pipeline is ready for opening night."
        )
        results: dict[str, Any] = {}
        if self.cfg.telegram:
            try:
                results["telegram"] = telegram_alert(
                    bot_token=self.cfg.telegram_bot_token,
                    chat_id=self.cfg.telegram_chat_id,
                    body=body,
                    booking_url=booking_url,
                    session=self.session,
                )
            except Exception as exc:
                results["telegram"] = {"sent": False, "error": str(exc)}

        if self.cfg.ntfy_topic:
            try:
                results["ntfy"] = ntfy_alert(
                    topic=self.cfg.ntfy_topic,
                    title=title,
                    body=body,
                    url=booking_url,
                    urgent=True,
                    server=self.cfg.ntfy_server,
                    token=self.cfg.ntfy_token,
                    session=self.session,
                )
            except Exception as exc:
                results["ntfy"] = {"sent": False, "error": str(exc)}
        return results

    def send_health_alert(self, title: str, body: str) -> dict[str, Any]:
        """Watcher-health notice (blind / recovered): high priority, never escalates."""
        logger.warning("HEALTH: %s — %s", title, body.replace("\n", " "))
        if self.dry_run:
            print(f"\n[DRY-RUN HEALTH ALERT] {title}\n{body}\n")
            return {"dry_run": True}
        results: dict[str, Any] = {}
        if self.cfg.telegram:
            try:
                results["telegram"] = telegram_alert(
                    bot_token=self.cfg.telegram_bot_token,
                    chat_id=self.cfg.telegram_chat_id,
                    body=body,
                    session=self.session,
                )
            except Exception as exc:
                results["telegram"] = {"sent": False, "error": str(exc)}
        if self.cfg.ntfy_topic:
            try:
                results["ntfy"] = ntfy_alert(
                    topic=self.cfg.ntfy_topic,
                    title=title,
                    body=body,
                    server=self.cfg.ntfy_server,
                    token=self.cfg.ntfy_token,
                    session=self.session,
                    priority="high",
                    tags="warning",
                )
            except Exception as exc:
                results["ntfy"] = {"sent": False, "error": str(exc)}
        return results

    def _start_escalation(
        self,
        ascii_title: str,
        body: str,
        url: str,
        ack_token: Optional[str],
    ) -> None:
        thread = threading.Thread(
            target=self._escalation_worker,
            args=(ascii_title, body, url, ack_token),
            daemon=True,
            name="ntfy-escalation",
        )
        with self._lock:
            self._threads = [t for t in self._threads if t.is_alive()]
            self._threads.append(thread)
        thread.start()

    def _escalation_worker(
        self,
        ascii_title: str,
        body: str,
        url: str,
        ack_token: Optional[str],
    ) -> None:
        interval_sec = self.cfg.escalate_after_minutes * 60.0
        for round_num in range(2, self.cfg.max_escalations + 1):
            if self._wait_or_ack(interval_sec, ack_token):
                logger.info("Escalation stopped before round %d (cancelled or acknowledged)", round_num)
                return
            try:
                ntfy_alert(
                    topic=self.cfg.ntfy_topic,
                    title=f"[REPEAT {round_num}/{self.cfg.max_escalations}] {ascii_title}",
                    body=body,
                    url=url,
                    urgent=True,
                    server=self.cfg.ntfy_server,
                    token=self.cfg.ntfy_token,
                    session=self.session,
                )
                logger.info("Sent ntfy escalation round %d/%d", round_num, self.cfg.max_escalations)
            except Exception as exc:
                logger.error("ntfy escalation round %d failed: %s", round_num, exc)

    def _wait_or_ack(self, interval_sec: float, ack_token: Optional[str]) -> bool:
        """Wait `interval_sec`; True if shutting down or the user silenced the alarm (/stop, 🔕)."""
        deadline = time.monotonic() + interval_sec
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if self._stop_event.wait(timeout=min(0.5, remaining)):
                return True
            if self._ack_event.is_set():
                return True

    def acknowledge(self) -> bool:
        """Silence running alarm escalations. Returns True if any alarm was still repeating."""
        with self._lock:
            active = any(t.is_alive() for t in self._threads)
        self._ack_event.set()
        return active
