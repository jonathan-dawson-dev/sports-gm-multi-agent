"""Unit tests for SQLiteCacheStore and live_data tools with mocked HTTP/API calls."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pandas as pd

from src.providers.store import (
    DynamoDBCacheStore,
    FirestoreCacheStore,
    SQLiteCacheStore,
    get_store,
)
from src.tools.live_data import (
    fetch_player_stats,
    fetch_team_cap_sheet,
    fetch_trade_injury_news,
)


def test_sqlite_cache_store_ttl_and_crud(tmp_path: Path) -> None:
    store = SQLiteCacheStore(tmp_path / "cache.db")
    store.set("k1", {"a": 1}, ttl_seconds=60)
    assert store.get("k1") == {"a": 1}

    store.set("expired", {"b": 2}, ttl_seconds=-1)
    assert store.get("expired") is None

    store.delete("k1")
    assert store.get("k1") is None

    mem_store = SQLiteCacheStore(":memory:")
    mem_store.set("mem_key", {"ok": True}, ttl_seconds=60)
    assert mem_store.get("mem_key") == {"ok": True}


def test_firestore_cache_store_ttl_and_crud() -> None:
    docs: dict[str, dict] = {}

    class _FakeDocSnap:
        def __init__(self, data: dict | None) -> None:
            self._data = data
            self.exists = data is not None

        def to_dict(self) -> dict | None:
            return self._data

    class _FakeDocRef:
        def __init__(self, doc_id: str) -> None:
            self._doc_id = doc_id

        def get(self) -> _FakeDocSnap:
            return _FakeDocSnap(docs.get(self._doc_id))

        def set(self, payload: dict) -> None:
            docs[self._doc_id] = payload

        def delete(self) -> None:
            docs.pop(self._doc_id, None)

    mock_client = MagicMock()
    mock_client.collection.return_value.document.side_effect = _FakeDocRef

    store = FirestoreCacheStore(client=mock_client)
    store.set("player:1", {"ppg": 25.0}, ttl_seconds=60)
    assert store.get("player:1") == {"ppg": 25.0}

    # Simulate expired TTL
    doc_id = store._doc_id("player:1")
    docs[doc_id]["expires_at"] = datetime.now(UTC) - timedelta(seconds=10)
    assert store.get("player:1") is None


def test_dynamodb_cache_store_ttl_and_crud(monkeypatch) -> None:
    items: dict[str, dict] = {}
    mock_table = MagicMock()
    mock_table.put_item.side_effect = lambda Item: items.__setitem__(Item["pk"], Item)
    mock_table.get_item.side_effect = lambda Key: {"Item": items.get(Key["pk"])}
    mock_table.delete_item.side_effect = lambda Key: items.pop(Key["pk"], None)

    store = DynamoDBCacheStore(table=mock_table)
    store.set("cap:LAL", {"payroll": 195_000_000}, ttl_seconds=60)
    assert store.get("cap:LAL") == {"payroll": 195_000_000}

    store.set("cap:OLD", {"payroll": 100}, ttl_seconds=-10)
    assert store.get("cap:OLD") is None

    monkeypatch.setenv("STORE_PROVIDER", "sqlite")
    assert isinstance(get_store(":memory:"), SQLiteCacheStore)


def test_fetch_player_stats_live_and_cached(tmp_path: Path) -> None:
    store = SQLiteCacheStore(tmp_path / "cache.db")
    df = pd.DataFrame(
        [
            {
                "PLAYER_ID": 1628369,
                "PLAYER_NAME": "Jayson Tatum",
                "TEAM_ABBREVIATION": "BOS",
                "GP": 25,
                "PTS": 28.4,
                "REB": 8.7,
                "AST": 5.5,
                "FG_PCT": 0.472,
                "TS_PCT": 0.610,
            }
        ]
    )
    mock_endpoint = MagicMock()
    mock_endpoint.get_data_frames.return_value = [df]

    with patch(
        "src.tools.live_data.leaguedashplayerstats.LeagueDashPlayerStats",
        return_value=mock_endpoint,
    ) as mock_cls:
        live_player = fetch_player_stats("Jayson Tatum", store=store)
        assert live_player.source == "live"
        assert live_player.team == "BOS"
        assert live_player.ppg == 28.4
        assert mock_cls.call_count == 1
        _, kwargs = mock_cls.call_args
        assert kwargs["season"] == "2026-27"
        assert "User-Agent" in kwargs["headers"]
        assert kwargs["timeout"] > 0

        cached_player = fetch_player_stats("Jayson Tatum", store=store)
        assert cached_player.source == "cache"
        assert cached_player.ppg == 28.4
        assert mock_cls.call_count == 1


def test_fetch_player_stats_fallback_on_blocked_nba_api(tmp_path: Path) -> None:
    store = SQLiteCacheStore(tmp_path / "cache.db")

    with patch(
        "src.tools.live_data.leaguedashplayerstats.LeagueDashPlayerStats",
        side_effect=TimeoutError("stats.nba.com timed out"),
    ):
        known = fetch_player_stats("LeBron James", store=store)
        assert known.source == "fallback"
        assert known.team == "LAL"
        assert known.ppg > 0

        unknown = fetch_player_stats("Rookie Prospect", store=store)
        assert unknown.source == "fallback"
        assert unknown.name == "Rookie Prospect"


def test_fetch_team_cap_sheet_parses_html_and_caches(tmp_path: Path) -> None:
    store = SQLiteCacheStore(tmp_path / "cache.db")
    sample_html = """
    <html><body>
      <table id="contracts">
        <tr><th>Player</th><th>2025-26</th><th>2026-27</th></tr>
        <tr><td>Jayson Tatum</td><td>$54,126,450</td><td>$58,537,600</td></tr>
        <tr><td>Jaylen Brown</td><td>$53,142,264</td><td>$57,078,728</td></tr>
        <tr><td>Team Totals</td><td>$210,000,000</td><td>$225,000,000</td></tr>
      </table>
    </body></html>
    """
    mock_response = MagicMock()
    mock_response.text = sample_html
    mock_response.raise_for_status = MagicMock()

    with patch("src.tools.live_data.httpx.Client") as mock_client_cls:
        mock_client = mock_client_cls.return_value.__enter__.return_value
        mock_client.get.return_value = mock_response

        sheet = fetch_team_cap_sheet("BOS", store=store)
        assert sheet.source == "live"
        assert sheet.team == "BOS"
        assert sheet.total_payroll == 225_000_000
        assert sheet.apron_status == "second_apron"
        assert len(sheet.players) == 2
        assert sheet.players[0].salary == 58_537_600

        cached_sheet = fetch_team_cap_sheet("BOS", store=store)
        assert cached_sheet.source == "cache"
        assert mock_client.get.call_count == 1


def test_fetch_team_cap_sheet_fallback_on_http_error(tmp_path: Path) -> None:
    store = SQLiteCacheStore(tmp_path / "cache.db")
    req = httpx.Request("GET", "https://example.com")
    resp = httpx.Response(429, request=req)

    with patch("src.tools.live_data.httpx.Client") as mock_client_cls:
        mock_client = mock_client_cls.return_value.__enter__.return_value
        mock_client.get.side_effect = httpx.HTTPStatusError("429", request=req, response=resp)

        sheet = fetch_team_cap_sheet("LAL", store=store)
        assert sheet.source == "fallback"
        assert sheet.team == "LAL"


def test_fetch_trade_injury_news_live_cached_and_fallback(tmp_path: Path) -> None:
    store = SQLiteCacheStore(tmp_path / "cache.db")
    mock_ddgs = MagicMock()
    mock_ddgs.text.return_value = [
        {
            "title": "Lakers injury update",
            "href": "https://example.com/news",
            "body": "Starter listed as probable.",
        }
    ]

    with patch("src.tools.live_data.DDGS", return_value=mock_ddgs):
        results = fetch_trade_injury_news("Lakers injury 2026", store=store)
        assert len(results) == 1
        assert results[0]["title"] == "Lakers injury update"
        assert mock_ddgs.text.call_count == 1

        cached = fetch_trade_injury_news("Lakers injury 2026", store=store)
        assert cached == results
        assert mock_ddgs.text.call_count == 1

    with patch("src.tools.live_data.DDGS", side_effect=RuntimeError("rate limited")):
        fallback = fetch_trade_injury_news("Celtics trade rumors", store=store)
        assert fallback == []
