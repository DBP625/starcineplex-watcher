"""Interactive Telegram bot: answers commands from your chat between poll cycles.

No webhook server needed: the watcher long-polls Telegram's getUpdates while it waits for the
next cycle, so this works the same on a PC and on GitHub Actions. Only the configured
TELEGRAM_CHAT_ID is answered; anyone else who finds the bot is ignored.

Commands:
    /status            watcher health, dates, what's on sale, best seats seen
    /shows             open Doomsday showtimes with Book buttons
    /seats [day]       live best-seat check for each open show (e.g. /seats 18)
    /stop              silence a repeating alarm (also the 🔕 button on alerts)
    /pause, /resume    mute / unmute ticket alerts
    /group N           seats needed together (1-10)
    /pref back|middle|front
    /help
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional, Protocol

import requests

from src.differ import load as load_state, save as save_state
from src.models import SeatRecommendation, Showtime
from src.notifier import SILENCE_CALLBACK, format_date_human

logger = logging.getLogger(__name__)

STALE_MESSAGE_SECONDS = 600  # ignore commands older than this when a run starts
MAX_SEAT_CHECKS = 8          # live seat-map fetches per /seats request
PREFERENCES = ("back", "middle", "front")

COMMANDS = [
    ("status", "Watcher health and what's on sale"),
    ("shows", "Open Doomsday showtimes with Book buttons"),
    ("seats", "Live best seats now (optional day, e.g. /seats 18)"),
    ("stop", "Silence a repeating alarm"),
    ("pause", "Mute ticket alerts"),
    ("resume", "Unmute ticket alerts"),
    ("group", "Seats needed together, e.g. /group 4"),
    ("pref", "Where to sit: /pref back | middle | front"),
    ("help", "List commands"),
]


class EngineView(Protocol):
    """What the bot needs from WatcherEngine (kept as a protocol to avoid a circular import)."""

    cfg: Any
    last_cycle_ok: bool
    last_cycle_error: str
    last_check_at: Optional[datetime]
    last_dates: list[str]
    last_shows: dict[str, list[Showtime]]

    def live_seat_report(
        self, date: Optional[str] = None, max_shows: int = MAX_SEAT_CHECKS
    ) -> tuple[Optional[str], list[tuple[Showtime, Optional[SeatRecommendation], str]]]: ...


class TelegramBot:
    def __init__(
        self,
        engine: EngineView,
        dispatcher: Any,
        health: Any = None,
        session: Optional[requests.Session] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.engine = engine
        self.cfg = engine.cfg
        self.dispatcher = dispatcher
        self.health = health
        self.token = self.cfg.alerts.telegram_bot_token
        self.chat_id = str(self.cfg.alerts.telegram_chat_id)
        # Own session: the alarm escalation threads use the dispatcher's.
        self.session = session or requests.Session()
        self.clock = clock
        self.started_at = clock()
        self.offset: Optional[int] = load_state(self.cfg.watch.state_file).get("telegram_offset")
        self._warned_strangers: set[str] = set()

    # --------------------------------------------------------------- transport
    def _api(self, method: str, http_timeout: float = 15.0, **payload: Any) -> Any:
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        resp = self.session.post(url, json=payload, timeout=http_timeout)
        data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"Telegram {method} failed: {data.get('description')}")
        return data.get("result")

    def send(self, text: str, buttons: Optional[list[tuple[str, str]]] = None) -> None:
        payload: dict[str, Any] = {"chat_id": self.chat_id, "text": text, "disable_web_page_preview": True}
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": [[{"text": t, "url": u}] for t, u in buttons]}
        try:
            self._api("sendMessage", **payload)
        except Exception as exc:
            logger.error("Telegram reply failed: %s", exc)

    def setup(self) -> None:
        """Register the command menu shown when you type '/' in the chat."""
        try:
            self._api("setMyCommands", commands=[{"command": c, "description": d} for c, d in COMMANDS])
        except Exception as exc:
            logger.warning("Could not register Telegram command menu: %s", exc)

    def poll(self, wait_seconds: float) -> int:
        """Long-poll Telegram for up to `wait_seconds` and handle what arrives. Returns updates handled."""
        params: dict[str, Any] = {
            "timeout": max(0, int(wait_seconds)),
            "allowed_updates": ["message", "callback_query"],
        }
        if self.offset is not None:
            params["offset"] = self.offset
        try:
            updates = self._api("getUpdates", http_timeout=wait_seconds + 15, **params) or []
        except Exception as exc:
            logger.warning("Telegram getUpdates failed: %s", exc)
            time.sleep(min(wait_seconds, 5.0))
            return 0

        for upd in updates:
            self.offset = int(upd["update_id"]) + 1
            try:
                self.handle_update(upd)
            except Exception:
                logger.exception("Telegram command handling failed")
        if updates:
            self._update_state(lambda st: st.__setitem__("telegram_offset", self.offset))
        return len(updates)

    # ---------------------------------------------------------------- routing
    def handle_update(self, upd: dict[str, Any]) -> None:
        cb = upd.get("callback_query")
        if cb:
            chat = str(((cb.get("message") or {}).get("chat") or {}).get("id") or "")
            if chat != self.chat_id:
                return
            if cb.get("data") == SILENCE_CALLBACK:
                was_ringing = self.dispatcher.acknowledge()
                note = "Alarm silenced" if was_ringing else "No alarm was ringing"
                try:
                    self._api("answerCallbackQuery", callback_query_id=cb["id"], text=note)
                except Exception:
                    pass
            return

        msg = upd.get("message") or {}
        chat = str((msg.get("chat") or {}).get("id") or "")
        if chat != self.chat_id:
            if chat and chat not in self._warned_strangers:
                self._warned_strangers.add(chat)
                logger.warning("Ignoring Telegram message from unknown chat %s", chat)
            return
        if float(msg.get("date") or 0) < self.started_at - STALE_MESSAGE_SECONDS:
            return  # sent while no watcher was running; don't replay old commands

        text = str(msg.get("text") or "").strip()
        if not text.startswith("/"):
            self.send("Send /help to see what I can do.")
            return
        parts = text.split()
        cmd = parts[0][1:].split("@", 1)[0].lower()
        args = parts[1:]
        handler = getattr(self, f"cmd_{cmd}", None)
        if handler is None:
            self.send(f"Unknown command /{cmd}. Send /help.")
            return
        logger.info("Telegram command: %s", text)
        handler(args)

    # --------------------------------------------------------------- commands
    def cmd_start(self, args: list[str]) -> None:
        self.cmd_help(args)

    def cmd_help(self, args: list[str]) -> None:
        lines = ["🎬 Doomsday Watcher commands", ""]
        lines += [f"/{c} — {d}" for c, d in COMMANDS]
        self.send("\n".join(lines))

    def cmd_status(self, args: list[str]) -> None:
        e = self.engine
        st = load_state(self.cfg.watch.state_file)
        settings = st.get("settings") or {}
        now = datetime.now(timezone.utc)

        if e.last_check_at is None:
            check = "not yet"
        else:
            ago = int((now - e.last_check_at).total_seconds())
            local = e.last_check_at.astimezone().strftime("%H:%M:%S")
            check = f"{local} ({ago}s ago)"
        if e.last_cycle_ok:
            health = "✅ OK"
        else:
            fails = getattr(self.health, "consecutive_failures", 0)
            health = f"❌ failing ({fails} cycle(s)): {e.last_cycle_error[:120]}"

        on_sale = [f"{_short_date(d)}: {len(shows)} show(s)" for d, shows in sorted(e.last_shows.items()) if shows]
        best = st.get("best_seat") or {}
        blocks = st.get("best_block") or {}
        best_lines = [
            f"{_short_date(k.split('|', 1)[-1])}: {blocks.get(k, '?')} ({best[k]:.0f}/100)"
            for k in sorted(best)
        ]
        until = self.cfg.watch.watch_until
        lines = [
            f"🎬 Avengers: Doomsday — {self.cfg.watch.cinema_name}",
            "",
            f"Last check: {check} {health}",
            f"Dates: {', '.join(_short_date(d) for d in e.last_dates) or '—'}",
            f"On sale: {'; '.join(on_sale) if on_sale else 'not yet'}",
        ]
        if best_lines:
            lines.append("Best seats seen: " + "; ".join(best_lines))
        lines += [
            f"Alerts: {'⏸ PAUSED' if settings.get('paused') else '🔔 ON'}",
            f"Seats: {self.cfg.seats.group_size} together, prefer {self.cfg.seats.preference}",
        ]
        if until is not None:
            lines.append(f"Watching until: {until.strftime('%d %b %H:%M')}")
        self.send("\n".join(lines))

    def cmd_shows(self, args: list[str]) -> None:
        shows = [(d, s) for d, lst in sorted(self.engine.last_shows.items()) for s in lst]
        if not shows:
            self.send("No Doomsday shows on sale yet at Bali Arcade. I'll alert you the minute they appear.")
            return
        lines = ["🎟 Open Doomsday showtimes", ""]
        buttons: list[tuple[str, str]] = []
        for d, s in shows:
            seats = f", {s.available_seats} seats left" if s.available_seats is not None else ""
            label = f"{_short_date(d)} {s.time}{' · ' + s.hall if s.hall else ''}"
            lines.append(f"• {label}{seats}")
            if s.booking_url and len(buttons) < 20:
                buttons.append((f"Book {label}", s.booking_url))
        self.send("\n".join(lines), buttons)

    def cmd_seats(self, args: list[str]) -> None:
        date = _resolve_day(args[0], self.engine.last_dates + list(self.engine.last_shows)) if args else None
        if args and date is None:
            self.send(f"Couldn't read the day {args[0]!r}. Try /seats 18 or /seats 2026-12-18.")
            return
        if not any(self.engine.last_shows.values()):
            self.send("No Doomsday shows on sale yet, so there are no seat maps to check.")
            return
        self.send("🔎 Checking live seat maps…")
        day, report = self.engine.live_seat_report(date=date)
        if not report:
            self.send(f"No open shows on {_short_date(date)}." if date else "No open shows found.")
            return
        g = self.cfg.seats.group_size
        lines = [f"💺 Best {g} together — {format_date_human(day or '')}", ""]
        buttons: list[tuple[str, str]] = []
        ranked = sorted(report, key=lambda r: -(r[1].best.score if r[1] else -1))
        for show, rec, status in ranked:
            head = f"{show.time}{' · ' + show.hall if show.hall else ''}"
            if rec is not None:
                lines.append(f"{head}: {rec.best.label} — {rec.best.score:.0f}/100, {rec.best.reason}")
                if rec.backups:
                    lines.append("   backups: " + " | ".join(b.label for b in rec.backups))
            elif status == "private":
                lines.append(f"{head}: seat map needs login — open it directly")
            elif status == "no_group":
                lines.append(f"{head}: no {g} seats together left")
            else:
                lines.append(f"{head}: seat map unavailable")
            if show.booking_url:
                buttons.append((f"Book {head}", show.booking_url))
        self.send("\n".join(lines), buttons)

    def cmd_stop(self, args: list[str]) -> None:
        was_ringing = self.dispatcher.acknowledge()
        self.send("🔕 Alarm silenced." if was_ringing else "No alarm is ringing. (Alerts stay on — /pause mutes them.)")

    def cmd_pause(self, args: list[str]) -> None:
        self._update_state(lambda st: _settings(st).__setitem__("paused", True))
        self.dispatcher.acknowledge()
        self.send("⏸ Ticket alerts paused. I'm still watching in the background. /resume to turn them back on.")

    def cmd_resume(self, args: list[str]) -> None:
        self._update_state(lambda st: _settings(st).__setitem__("paused", False))
        self.send("🔔 Ticket alerts are back on.")

    def cmd_group(self, args: list[str]) -> None:
        try:
            n = int(args[0])
            if not 1 <= n <= 10:
                raise ValueError
        except (IndexError, ValueError):
            self.send(f"Usage: /group N (1–10). Currently {self.cfg.seats.group_size}.")
            return
        self._change_seat_setting("group_size", n)
        self.cfg.seats.group_size = n
        self.send(f"👥 Now looking for {n} seats together. Send /seats to see the best right now.")

    def cmd_pref(self, args: list[str]) -> None:
        pref = args[0].lower() if args else ""
        if pref not in PREFERENCES:
            self.send(f"Usage: /pref back | middle | front. Currently {self.cfg.seats.preference}.")
            return
        self._change_seat_setting("preference", pref)
        self.cfg.seats.preference = pref
        self.send(f"🎯 Now preferring {pref} rows. Send /seats to see the best right now.")

    # ---------------------------------------------------------------- helpers
    def _change_seat_setting(self, key: str, value: Any) -> None:
        def apply(st: dict[str, Any]) -> None:
            _settings(st)[key] = value
            # Scores under the old rules aren't comparable: start a fresh baseline so the
            # next cycle doesn't fire a bogus "better seats" alert.
            st["best_seat"] = {}
            st["best_block"] = {}

        self._update_state(apply)

    def _update_state(self, fn: Callable[[dict[str, Any]], Any]) -> None:
        st = load_state(self.cfg.watch.state_file)
        fn(st)
        save_state(st, self.cfg.watch.state_file)


def _settings(state: dict[str, Any]) -> dict[str, Any]:
    s = state.get("settings")
    if not isinstance(s, dict):
        s = state["settings"] = {}
    return s


def _short_date(iso: Optional[str]) -> str:
    try:
        return datetime.strptime(str(iso), "%Y-%m-%d").strftime("%d %b").lstrip("0")
    except ValueError:
        return str(iso)


def _resolve_day(arg: str, known_dates: list[str]) -> Optional[str]:
    """'18' / '2026-12-18' -> an ISO date (day numbers are matched against watched dates)."""
    arg = arg.strip()
    try:
        return datetime.strptime(arg, "%Y-%m-%d").date().isoformat()
    except ValueError:
        pass
    if arg.isdigit():
        day = int(arg)
        for d in sorted(set(known_dates)):
            if d[-2:].isdigit() and int(d[-2:]) == day:
                return d
    return None
