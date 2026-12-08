"""Real-time 2026-27 NBA web data layer with 6-hour read-through cache and fallbacks."""

from __future__ import annotations

import logging
import re
from typing import Any

import httpx
from bs4 import BeautifulSoup
from ddgs import DDGS
from nba_api.stats.endpoints import leaguedashplayerstats
from opentelemetry import trace

from src.models import Player, TeamCapSheet
from src.providers.store import DEFAULT_TTL_SECONDS, CacheStore, get_store
from src.tools.cap_validator import SALARY_CAP_2026_27, classify_apron_status

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

SEASON_2026_27 = "2026-27"
DEFAULT_TIMEOUT_SECONDS = 10.0

NBA_BROWSER_HEADERS: dict[str, str] = {
    "Host": "stats.nba.com",
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nba.com/",
    "Origin": "https://www.nba.com",
    "x-nba-stats-origin": "stats",
    "x-nba-stats-token": "true",
    "Connection": "keep-alive",
}

WEB_BROWSER_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

# Resilient fallback stats if stats.nba.com blocks cloud IPs or times out
_FALLBACK_PLAYERS: dict[str, dict[str, Any]] = {
    "lebron james": {
        "player_id": "2544",
        "name": "LeBron James",
        "team": "LAL",
        "position": "F",
        "salary": 52_627_153,
        "ppg": 23.8,
        "rpg": 7.5,
        "apg": 8.4,
        "fg_pct": 0.518,
        "ts_pct": 0.612,
        "games_played": 20,
    },
    "jayson tatum": {
        "player_id": "1628369",
        "name": "Jayson Tatum",
        "team": "BOS",
        "position": "F",
        "salary": 58_537_600,
        "ppg": 27.6,
        "rpg": 8.5,
        "apg": 5.2,
        "fg_pct": 0.468,
        "ts_pct": 0.604,
        "games_played": 22,
    },
    "stephen curry": {
        "player_id": "201939",
        "name": "Stephen Curry",
        "team": "GSW",
        "position": "G",
        "salary": 62_587_158,
        "ppg": 25.4,
        "rpg": 4.6,
        "apg": 6.1,
        "fg_pct": 0.455,
        "ts_pct": 0.625,
        "games_played": 21,
    },
}


def _parse_salary_str(raw: str) -> int:
    """Convert a formatted dollar string like '$51,415,938' into an integer."""
    digits = re.sub(r"[^\d]", "", raw)
    return int(digits) if digits else 0


def fetch_player_stats(
    player_name: str,
    season: str = SEASON_2026_27,
    store: CacheStore | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> Player:
    """Fetch live 2026-27 player stats via nba_api with cache and fallback."""
    cache = store or get_store()
    cache_key = f"player_stats:{season}:{player_name.strip().lower()}"

    with tracer.start_as_current_span("live_data.fetch_player_stats") as span:
        span.set_attribute("player.name", player_name)
        span.set_attribute("nba.season", season)

        cached = cache.get(cache_key)
        if isinstance(cached, dict):
            span.set_attribute("cache.hit", True)
            return Player(**{**cached, "source": "cache"})

        span.set_attribute("cache.hit", False)

        try:
            endpoint = leaguedashplayerstats.LeagueDashPlayerStats(
                season=season,
                per_mode_detailed="PerGame",
                headers=NBA_BROWSER_HEADERS,
                timeout=timeout,
            )
            data_frames = endpoint.get_data_frames()
            if data_frames:
                df = data_frames[0]
                matches = df[df["PLAYER_NAME"].str.lower() == player_name.strip().lower()]
                if not matches.empty:
                    row = matches.iloc[0]
                    gp = int(row.get("GP", 0) or 0)
                    pts = float(row.get("PTS", 0.0) or 0.0)
                    reb = float(row.get("REB", 0.0) or 0.0)
                    ast = float(row.get("AST", 0.0) or 0.0)
                    fg_pct = float(row.get("FG_PCT", 0.0) or 0.0)
                    ts_pct = float(row.get("TS_PCT", fg_pct) or fg_pct)
                    player = Player(
                        player_id=str(row.get("PLAYER_ID", "")),
                        name=str(row.get("PLAYER_NAME", player_name)),
                        team=str(row.get("TEAM_ABBREVIATION", "")),
                        salary=0,
                        ppg=pts,
                        rpg=reb,
                        apg=ast,
                        fg_pct=min(max(fg_pct, 0.0), 1.0),
                        ts_pct=min(max(ts_pct, 0.0), 1.0),
                        games_played=gp,
                        season=season,
                        source="live",
                    )
                    cache.set(cache_key, player.model_dump(), ttl_seconds=DEFAULT_TTL_SECONDS)
                    return player
        except Exception as exc:  # noqa: BLE001
            span.set_attribute("fallback.reason", str(exc))
            logger.warning("nba_api lookup failed for %s: %s", player_name, exc)

        fallback_data = _FALLBACK_PLAYERS.get(player_name.strip().lower())
        if fallback_data:
            return Player(**fallback_data, season=season, source="fallback")

        return Player(
            name=player_name,
            team="UNK",
            salary=0,
            season=season,
            source="fallback",
        )


def parse_team_salary_html(html: str, team_abbr: str, season: str = SEASON_2026_27) -> TeamCapSheet:
    """Parse an HTML team salary table into a TeamCapSheet for the requested season."""
    soup = BeautifulSoup(html, "html.parser")
    players: list[Player] = []
    parsed_total = 0

    table = soup.find("table")
    if table is not None:
        season_col_idx: int | None = None
        for row in table.find_all("tr"):
            cells = [c.get_text(strip=True) for c in row.find_all(["th", "td"])]
            if len(cells) < 2:
                continue
            name_cell = cells[0]
            lowered = name_cell.lower()
            if not name_cell or lowered in ("player", "name"):
                for idx, header in enumerate(cells[1:], start=1):
                    if season in header:
                        season_col_idx = idx
                        break
                continue

            salary_val = 0
            if season_col_idx is not None and season_col_idx < len(cells):
                salary_val = _parse_salary_str(cells[season_col_idx])
            else:
                for cell in cells[1:]:
                    if "$" in cell:
                        salary_val = _parse_salary_str(cell)
                        if salary_val > 0:
                            break

            if "total" in lowered:
                parsed_total = salary_val
                continue
            if salary_val > 0:
                players.append(
                    Player(
                        name=name_cell,
                        team=team_abbr.upper(),
                        salary=salary_val,
                        season=season,
                        source="live",
                    )
                )

    total_payroll = parsed_total if parsed_total > 0 else sum(p.salary for p in players)
    cap_space = max(0, SALARY_CAP_2026_27 - total_payroll)
    apron_status = classify_apron_status(total_payroll)

    return TeamCapSheet(
        team=team_abbr.upper(),
        season=season,
        total_payroll=total_payroll,
        cap_space=cap_space,
        apron_status=apron_status,
        players=players,
        source="live",
    )


def fetch_team_cap_sheet(
    team_abbr: str,
    url: str | None = None,
    season: str = SEASON_2026_27,
    store: CacheStore | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> TeamCapSheet:
    """Fetch and parse a 2026-27 team salary table via httpx + BeautifulSoup with fallback."""
    team_code = team_abbr.strip().upper()
    cache = store or get_store()
    cache_key = f"team_cap:{season}:{team_code}"

    with tracer.start_as_current_span("live_data.fetch_team_cap_sheet") as span:
        span.set_attribute("nba.team", team_code)
        span.set_attribute("nba.season", season)

        cached = cache.get(cache_key)
        if isinstance(cached, dict):
            span.set_attribute("cache.hit", True)
            return TeamCapSheet(**{**cached, "source": "cache"})

        span.set_attribute("cache.hit", False)
        target_url = url or f"https://www.basketball-reference.com/contracts/{team_code}.html"

        try:
            with httpx.Client(
                headers=WEB_BROWSER_HEADERS, timeout=timeout, follow_redirects=True
            ) as client:
                response = client.get(target_url)
                response.raise_for_status()
                cap_sheet = parse_team_salary_html(response.text, team_code, season=season)
                if cap_sheet.total_payroll > 0 or cap_sheet.players:
                    cache.set(cache_key, cap_sheet.model_dump(), ttl_seconds=DEFAULT_TTL_SECONDS)
                    return cap_sheet
        except Exception as exc:  # noqa: BLE001
            span.set_attribute("fallback.reason", str(exc))
            logger.warning("Team cap sheet fetch failed for %s: %s", team_code, exc)

        return TeamCapSheet(
            team=team_code,
            season=season,
            total_payroll=SALARY_CAP_2026_27,
            cap_space=0,
            apron_status="below_cap",
            players=[],
            source="fallback",
        )


def fetch_trade_injury_news(
    query: str,
    max_results: int = 5,
    store: CacheStore | None = None,
) -> list[dict[str, str]]:
    """Query recent NBA trade and injury news via ddgs with 6-hour cache and fallback."""
    cache = store or get_store()
    cache_key = f"news:{query.strip().lower()}:{max_results}"

    with tracer.start_as_current_span("live_data.fetch_trade_injury_news") as span:
        span.set_attribute("news.query", query)
        span.set_attribute("news.max_results", max_results)

        cached = cache.get(cache_key)
        if isinstance(cached, list):
            span.set_attribute("cache.hit", True)
            return cached

        span.set_attribute("cache.hit", False)

        try:
            raw_results = DDGS().text(query, max_results=max_results)
            cleaned: list[dict[str, str]] = [
                {
                    "title": str(item.get("title", "")),
                    "href": str(item.get("href", "")),
                    "body": str(item.get("body", "")),
                }
                for item in (raw_results or [])
            ]
            cache.set(cache_key, cleaned, ttl_seconds=DEFAULT_TTL_SECONDS)
            return cleaned
        except Exception as exc:  # noqa: BLE001
            span.set_attribute("fallback.reason", str(exc))
            logger.warning("ddgs news search failed for %r: %s", query, exc)
            return []
