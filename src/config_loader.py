"""Configuration loader with schema validation and environment variable overrides."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import yaml
from dotenv import load_dotenv


PLACEHOLDER_MARKER = "REPLACE_FROM_DEVTOOLS"


@dataclass
class SeatWeights:
    row: float = 0.50
    center: float = 0.35
    edge_penalty: float = 0.10
    row_space: float = 0.05


@dataclass
class MovieConfig:
    title_match: list[str]
    exclude_match: list[str] = field(default_factory=list)
    site_movie_id: Optional[str] = None
    title: str = ""  # display name of the default watch (e.g. "Avengers: Doomsday")


@dataclass
class WatchConfig:
    cinema_id: str
    cinema_name: str
    cinema_match: list[str]
    dates: list[str]
    wildcard_first_available: bool = True
    poll_seconds: int = 60
    seat_recheck_seconds: int = 0  # how often to re-read seat maps of known shows (0 = every cycle)
    request_delay_seconds: float = 1.2
    keep_watching_after_drop: bool = True
    watch_until: Optional[datetime] = None
    state_file: str = "state.json"
    health_alert_after_failures: int = 5


@dataclass
class SeatsConfig:
    group_size: int = 3
    preference: str = "back"
    weights: SeatWeights = field(default_factory=SeatWeights)
    avoid_last_row: bool = True
    alert_if_better_by: float = 6.0
    max_backups: int = 2


@dataclass
class AlertsConfig:
    telegram: bool = True
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    ntfy_server: str = "https://ntfy.sh"
    ntfy_topic: str = ""
    ntfy_token: str = ""
    escalate_after_minutes: float = 3.0
    max_escalations: int = 4
    ack_via_telegram: bool = False   # legacy name for telegram_commands
    telegram_commands: bool = True   # interactive bot: /status /shows /seats /stop ...
    quiet_hours: Optional[dict[str, Any]] = None


KICHOLE_API_BASE = "https://api.kichole.com"
KICHOLE_SITE_BASE = "https://starcineplex.com"
STAR_CINEPLEX_ORG_ID = "0ab00001-0000-0000-0000-000000000001"


@dataclass
class EndpointsConfig:
    # "kichole": current starcineplex.com platform (public JSON API, no setup needed).
    # "generic": manual JSON URLs below + Playwright fallback (legacy / other sites).
    provider: str = "kichole"
    kichole_api_base: str = KICHOLE_API_BASE
    kichole_site_base: str = KICHOLE_SITE_BASE
    kichole_org_id: str = STAR_CINEPLEX_ORG_ID
    kichole_venue_id: str = ""
    kichole_venue_slug: str = "bali-arcade"
    booking_url: str = "https://starcineplex.com/"
    showtime_page_url: str = "https://www.cineplexbd.com/show-time"
    movies: str = PLACEHOLDER_MARKER
    showtimes: str = PLACEHOLDER_MARKER
    seatplan: str = PLACEHOLDER_MARKER
    method: str = "GET"
    timeout_seconds: int = 12
    seat_map_public: bool = True
    extra_headers: dict[str, str] = field(default_factory=dict)

    def is_configured(self, name: str) -> bool:
        val = getattr(self, name, "")
        return bool(val) and PLACEHOLDER_MARKER not in str(val)


@dataclass
class PlaywrightConfig:
    enabled: bool = True
    headless: bool = True
    timeout_ms: int = 25000
    wait_after_load_ms: int = 2500
    selectors: dict[str, str] = field(default_factory=dict)


@dataclass
class AppConfig:
    movie: MovieConfig
    watch: WatchConfig
    seats: SeatsConfig
    alerts: AlertsConfig
    endpoints: EndpointsConfig
    playwright: PlaywrightConfig


def _parse_watch_until(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value))


def load_config(config_path: str | Path = "config.yaml", env_path: Optional[str | Path] = ".env") -> AppConfig:
    """Load and validate config.yaml merged with .env secrets."""
    if env_path and Path(env_path).exists():
        load_dotenv(dotenv_path=env_path, override=False)
    else:
        load_dotenv(override=False)

    path = Path(config_path)
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")

    with path.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}

    if not isinstance(raw, dict):
        raise ValueError("config.yaml root must be a YAML mapping")

    movie_raw = raw.get("movie") or {}
    watch_raw = raw.get("watch") or {}
    seats_raw = raw.get("seats") or {}
    alerts_raw = raw.get("alerts") or {}
    ep_raw = raw.get("endpoints") or {}
    pw_raw = raw.get("playwright") or {}

    title_match = [str(t).strip().lower() for t in (movie_raw.get("title_match") or []) if str(t).strip()]
    if not title_match:
        raise ValueError("movie.title_match must contain at least one keyword")

    movie_cfg = MovieConfig(
        title=str(movie_raw.get("title") or "").strip(),
        title_match=title_match,
        exclude_match=[str(t).strip().lower() for t in (movie_raw.get("exclude_match") or []) if str(t).strip()],
        site_movie_id=(
            str(movie_raw["site_movie_id"])
            if movie_raw.get("site_movie_id") is not None
            else (str(movie_raw["tmdb_or_site_id"]) if movie_raw.get("tmdb_or_site_id") is not None else None)
        ),
    )

    cinema_id = str(watch_raw.get("cinema_id") or "chattogram").strip()
    watch_cfg = WatchConfig(
        cinema_id=cinema_id,
        cinema_name=str(watch_raw.get("cinema_name") or f"Star Cineplex {cinema_id.title()}"),
        cinema_match=[str(c).strip().lower() for c in (watch_raw.get("cinema_match") or [cinema_id]) if str(c).strip()],
        dates=[str(d).strip() for d in (watch_raw.get("dates") or []) if str(d).strip()],
        wildcard_first_available=bool(watch_raw.get("wildcard_first_available", True)),
        poll_seconds=max(10, int(watch_raw.get("poll_seconds", 60))),
        seat_recheck_seconds=max(0, int(watch_raw.get("seat_recheck_seconds", 0))),
        request_delay_seconds=max(0.0, float(watch_raw.get("request_delay_seconds", 1.2))),
        keep_watching_after_drop=bool(watch_raw.get("keep_watching_after_drop", True)),
        watch_until=_parse_watch_until(watch_raw.get("watch_until")),
        state_file=str(watch_raw.get("state_file") or "state.json"),
        health_alert_after_failures=max(0, int(watch_raw.get("health_alert_after_failures", 5))),
    )

    w_raw = seats_raw.get("weights") or {}
    weights = SeatWeights(
        row=float(w_raw.get("row", 0.50)),
        center=float(w_raw.get("center", 0.35)),
        edge_penalty=float(w_raw.get("edge_penalty", 0.10)),
        row_space=float(w_raw.get("row_space", 0.05)),
    )
    weight_sum = weights.row + weights.center + weights.edge_penalty + weights.row_space
    if weight_sum <= 0:
        raise ValueError("seats.weights sum must be positive")

    seats_cfg = SeatsConfig(
        group_size=max(1, int(seats_raw.get("group_size", 3))),
        preference=str(seats_raw.get("preference") or "back").strip().lower(),
        weights=weights,
        avoid_last_row=bool(seats_raw.get("avoid_last_row", True)),
        alert_if_better_by=float(seats_raw.get("alert_if_better_by", 6.0)),
        max_backups=max(0, int(seats_raw.get("max_backups", 2))),
    )

    alerts_cfg = AlertsConfig(
        telegram=bool(alerts_raw.get("telegram", True)),
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
        ntfy_server=str(alerts_raw.get("ntfy_server") or "https://ntfy.sh").rstrip("/"),
        ntfy_topic=(os.getenv("NTFY_TOPIC") or str(alerts_raw.get("ntfy_topic") or "")).strip(),
        ntfy_token=os.getenv("NTFY_TOKEN", "").strip(),
        escalate_after_minutes=max(0.1, float(alerts_raw.get("escalate_after_minutes", 3.0))),
        max_escalations=max(1, int(alerts_raw.get("max_escalations", 4))),
        ack_via_telegram=bool(alerts_raw.get("ack_via_telegram", False)),
        telegram_commands=bool(alerts_raw.get("telegram_commands", True))
        or bool(alerts_raw.get("ack_via_telegram", False)),
        quiet_hours=alerts_raw.get("quiet_hours"),
    )

    extra_headers = dict(ep_raw.get("extra_headers") or {})
    if os.getenv("CINEPLEX_AUTH_HEADER"):
        extra_headers["Authorization"] = os.environ["CINEPLEX_AUTH_HEADER"].strip()
    if os.getenv("CINEPLEX_COOKIE"):
        extra_headers["Cookie"] = os.environ["CINEPLEX_COOKIE"].strip()

    provider = str(ep_raw.get("provider") or "kichole").strip().lower()
    if provider not in ("kichole", "generic"):
        raise ValueError("endpoints.provider must be 'kichole' or 'generic'")
    k_raw = ep_raw.get("kichole") or {}

    ep_cfg = EndpointsConfig(
        provider=provider,
        kichole_api_base=str(k_raw.get("api_base") or KICHOLE_API_BASE).rstrip("/"),
        kichole_site_base=str(k_raw.get("site_base") or KICHOLE_SITE_BASE).rstrip("/"),
        kichole_org_id=str(k_raw.get("org_id") or STAR_CINEPLEX_ORG_ID).strip(),
        kichole_venue_id=str(k_raw.get("venue_id") or "").strip(),
        kichole_venue_slug=str(k_raw.get("venue_slug") or "bali-arcade").strip(),
        booking_url=str(ep_raw.get("booking_url") or "https://starcineplex.com/"),
        showtime_page_url=str(ep_raw.get("showtime_page_url") or "https://www.cineplexbd.com/show-time"),
        movies=str(ep_raw.get("movies") or PLACEHOLDER_MARKER),
        showtimes=str(ep_raw.get("showtimes") or PLACEHOLDER_MARKER),
        seatplan=str(ep_raw.get("seatplan") or PLACEHOLDER_MARKER),
        method=str(ep_raw.get("method") or "GET").upper(),
        timeout_seconds=max(3, int(ep_raw.get("timeout_seconds", 12))),
        seat_map_public=bool(ep_raw.get("seat_map_public", True)),
        extra_headers=extra_headers,
    )

    pw_cfg = PlaywrightConfig(
        enabled=bool(pw_raw.get("enabled", True)),
        headless=bool(pw_raw.get("headless", True)),
        timeout_ms=max(5000, int(pw_raw.get("timeout_ms", 25000))),
        wait_after_load_ms=max(0, int(pw_raw.get("wait_after_load_ms", 2500))),
        selectors=dict(pw_raw.get("selectors") or {}),
    )

    return AppConfig(
        movie=movie_cfg,
        watch=watch_cfg,
        seats=seats_cfg,
        alerts=alerts_cfg,
        endpoints=ep_cfg,
        playwright=pw_cfg,
    )
