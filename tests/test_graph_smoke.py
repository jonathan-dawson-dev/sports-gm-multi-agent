"""Smoke tests for LLM provider config, LangGraph workflow, and FastAPI endpoints."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from src.graph import build_trade_graph
from src.main import app
from src.models import Player, TeamCapSheet, TradeProposal, TradeState
from src.providers.llm import get_llm


def _mock_llm_response(text: str) -> MagicMock:
    mock_llm = MagicMock()
    mock_llm.invoke.return_value = AIMessage(content=text)
    return mock_llm


def test_llm_provider_passes_thinking_level_for_gemini_4(monkeypatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.delenv("WORKER_MODEL", raising=False)
    monkeypatch.delenv("SYNTHESIS_MODEL", raising=False)
    with patch("src.providers.llm.ChatGoogleGenerativeAI") as mock_genai:
        get_llm(role="worker", thinking_level="low", provider_override="gemini_studio")
        _, kwargs = mock_genai.call_args
        assert kwargs["model"] == "gemini-4-hydrogen"
        assert kwargs["thinking_level"] == "low"
        assert "temperature" not in kwargs

    with patch("src.providers.llm.ChatVertexAI") as mock_vertex:
        get_llm(role="synthesis", thinking_level="high", provider_override="gcp_vertex")
        _, kwargs = mock_vertex.call_args
        assert kwargs["model"] == "gemini-4-neon"
        assert kwargs["model_kwargs"] == {"thinking_level": "high"}
        assert "temperature" not in kwargs

    with patch("src.providers.llm.ChatBedrockConverse") as mock_bedrock:
        get_llm(role="worker", provider_override="aws_bedrock")
        _, kwargs = mock_bedrock.call_args
        assert kwargs["model"] == "us.amazon.nova-2-lite-v1:0"

    monkeypatch.setenv("WANDB_API_KEY", "test-forge-key")
    with patch("src.providers.llm.ChatOpenAI") as mock_openai:
        get_llm(role="worker", provider_override="coreweave_forge")
        _, kwargs = mock_openai.call_args
        assert kwargs["model"] == "meta-llama/Llama-3.1-8B-Instruct"
        assert kwargs["base_url"] == "https://api.inference.wandb.ai/v1"
        assert kwargs["api_key"] == "test-forge-key"


def test_graph_legal_trade_approves_on_first_pass() -> None:
    proposal = TradeProposal(
        team_a="SAS",
        team_b="CHI",
        team_a_outgoing_players=[
            Player(name="Player A", team="SAS", salary=10_000_000, ppg=14.2, games_played=20)
        ],
        team_b_outgoing_players=[
            Player(name="Player B", team="CHI", salary=11_000_000, ppg=15.1, games_played=22)
        ],
    )
    team_a_cap = TeamCapSheet(team="SAS", total_payroll=140_000_000, apron_status="below_cap")
    team_b_cap = TeamCapSheet(team="CHI", total_payroll=175_000_000, apron_status="over_cap")

    with (
        patch("src.graph.fetch_trade_injury_news", return_value=[]),
        patch("src.graph.get_llm", return_value=_mock_llm_response("Mocked agent note.")),
    ):
        graph = build_trade_graph()
        result = TradeState.model_validate(
            graph.invoke(
                TradeState(
                    proposal=proposal,
                    team_a_cap_sheet=team_a_cap,
                    team_b_cap_sheet=team_b_cap,
                )
            )
        )

    assert result.status == "approved"
    assert result.iteration == 1
    assert result.cap_validation is not None and result.cap_validation.is_legal is True
    assert len(result.coach_notes) == 1
    assert len(result.gm_notes) == 1
    assert result.final_summary == "Mocked agent note."


def test_graph_illegal_trade_bounces_to_gm_up_to_max_iterations() -> None:
    # Second apron team aggregating 2 players -> illegal, bounces up to max_iterations=3
    proposal = TradeProposal(
        team_a="BOS",
        team_b="UTA",
        team_a_outgoing_players=[
            Player(name="P1", team="BOS", salary=10_000_000, ppg=10.0, games_played=20),
            Player(name="P2", team="BOS", salary=10_000_000, ppg=9.0, games_played=20),
        ],
        team_b_outgoing_players=[
            Player(name="Star", team="UTA", salary=18_000_000, ppg=22.0, games_played=20)
        ],
    )
    team_a_cap = TeamCapSheet(team="BOS", total_payroll=225_000_000, apron_status="second_apron")
    team_b_cap = TeamCapSheet(team="UTA", total_payroll=130_000_000, apron_status="below_cap")

    with (
        patch("src.graph.fetch_trade_injury_news", return_value=[]),
        patch("src.graph.get_llm", return_value=_mock_llm_response("Revision note.")),
    ):
        graph = build_trade_graph()
        result = TradeState.model_validate(
            graph.invoke(
                TradeState(
                    proposal=proposal,
                    team_a_cap_sheet=team_a_cap,
                    team_b_cap_sheet=team_b_cap,
                    max_iterations=3,
                )
            )
        )

    assert result.status == "max_iterations_reached"
    assert result.iteration == 3
    assert len(result.gm_notes) == 3
    assert result.cap_validation is not None and result.cap_validation.is_legal is False


def test_graph_gm_revises_second_apron_cash_and_picks_to_approval() -> None:
    # Iteration 1 fails due to Second Apron cash + 2033 swap; GM strips both -> Iteration 2 approved
    proposal = TradeProposal(
        team_a="BOS",
        team_b="UTA",
        team_a_outgoing_players=[
            Player(name="P1", team="BOS", salary=20_000_000, ppg=16.0, games_played=20)
        ],
        team_b_outgoing_players=[
            Player(name="P2", team="UTA", salary=18_000_000, ppg=15.0, games_played=20)
        ],
        team_a_outgoing_cash=500_000,
        team_a_outgoing_picks=["2033 1st Round Swap"],
    )
    team_a_cap = TeamCapSheet(team="BOS", total_payroll=225_000_000, apron_status="second_apron")
    team_b_cap = TeamCapSheet(team="UTA", total_payroll=130_000_000, apron_status="below_cap")

    with (
        patch("src.graph.fetch_trade_injury_news", return_value=[]),
        patch("src.graph.get_llm", return_value=_mock_llm_response("Revised proposal.")),
    ):
        graph = build_trade_graph()
        result = TradeState.model_validate(
            graph.invoke(
                TradeState(
                    proposal=proposal,
                    team_a_cap_sheet=team_a_cap,
                    team_b_cap_sheet=team_b_cap,
                    max_iterations=3,
                )
            )
        )

    assert result.status == "approved"
    assert result.iteration == 2
    assert result.proposal is not None
    assert result.proposal.team_a_outgoing_cash == 0
    assert result.proposal.team_a_outgoing_picks == []


def test_fastapi_health_and_simulate_trade() -> None:
    client = TestClient(app)
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"

    payload = {
        "proposal": {
            "team_a": "SAS",
            "team_b": "CHI",
            "team_a_outgoing_players": [
                {
                    "name": "Player A",
                    "team": "SAS",
                    "salary": 10000000,
                    "ppg": 12.0,
                    "games_played": 15,
                }
            ],
            "team_b_outgoing_players": [
                {
                    "name": "Player B",
                    "team": "CHI",
                    "salary": 10000000,
                    "ppg": 12.5,
                    "games_played": 15,
                }
            ],
        },
        "team_a_cap_sheet": {
            "team": "SAS",
            "total_payroll": 140000000,
            "apron_status": "below_cap",
        },
        "team_b_cap_sheet": {"team": "CHI", "total_payroll": 175000000, "apron_status": "over_cap"},
    }

    with (
        patch("src.graph.fetch_trade_injury_news", return_value=[]),
        patch("src.graph.get_llm", return_value=_mock_llm_response("API memo.")),
    ):
        resp = client.post("/simulate-trade", json=payload)

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "approved"
    assert body["final_summary"] == "API memo."


def test_fastapi_api_key_and_rate_limit(monkeypatch) -> None:
    from src.main import _request_timestamps

    _request_timestamps.clear()
    client = TestClient(app)

    monkeypatch.setenv("API_KEY", "super-secret-key")
    monkeypatch.setenv("RATE_LIMIT_RPM", "1")

    payload = {
        "proposal": {
            "team_a": "SAS",
            "team_b": "CHI",
            "team_a_outgoing_players": [
                {"name": "Player A", "team": "SAS", "salary": 10000000, "ppg": 12.0, "games_played": 15}
            ],
            "team_b_outgoing_players": [
                {"name": "Player B", "team": "CHI", "salary": 10000000, "ppg": 12.5, "games_played": 15}
            ],
        },
        "team_a_cap_sheet": {"team": "SAS", "total_payroll": 140000000, "apron_status": "below_cap"},
        "team_b_cap_sheet": {"team": "CHI", "total_payroll": 175000000, "apron_status": "over_cap"},
    }

    # Health & War-Room UI stay public
    assert client.get("/health").status_code == 200
    ui_resp = client.get("/")
    assert ui_resp.status_code == 200
    assert "NBA Front Office War Room" in ui_resp.text

    # Missing or wrong key -> 401
    assert client.post("/simulate-trade", json=payload).status_code == 401
    assert (
        client.post("/simulate-trade", json=payload, headers={"X-API-Key": "wrong"}).status_code
        == 401
    )

    with (
        patch("src.graph.fetch_trade_injury_news", return_value=[]),
        patch("src.graph.get_llm", return_value=_mock_llm_response("Auth memo.")),
    ):
        ok_resp = client.post(
            "/simulate-trade",
            json=payload,
            headers={"X-API-Key": "super-secret-key"},
        )
        assert ok_resp.status_code == 200

        # Second request within 60s exceeds RATE_LIMIT_RPM=1 -> 429
        rl_resp = client.post(
            "/simulate-trade",
            json=payload,
            headers={"X-API-Key": "super-secret-key"},
        )
        assert rl_resp.status_code == 429

    _request_timestamps.clear()


def test_structured_json_logging_embeds_otel_trace_ids() -> None:
    import json
    import logging

    from src.providers.telemetry import StructuredJsonFormatter, get_tracer

    tracer = get_tracer("test.logging")
    formatter = StructuredJsonFormatter()

    with tracer.start_as_current_span("test.span"):
        record = logging.LogRecord(
            name="test.logger",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="hello %s",
            args=("world",),
            exc_info=None,
        )
        parsed = json.loads(formatter.format(record))
        assert parsed["severity"] == "INFO"
        assert parsed["message"] == "hello world"
        assert len(parsed["trace_id"]) == 32
        assert len(parsed["span_id"]) == 16


def test_weave_tracing_noop_and_enabled(monkeypatch) -> None:
    from src.providers.telemetry import configure_weave, weave_op

    configure_weave.cache_clear()
    monkeypatch.delenv("WEAVE_PROJECT", raising=False)
    monkeypatch.delenv("WANDB_API_KEY", raising=False)
    assert configure_weave() is False

    @weave_op
    def _add(a: int, b: int) -> int:
        return a + b

    assert _add(2, 3) == 5

    configure_weave.cache_clear()
    monkeypatch.setenv("WEAVE_PROJECT", "sports-gm-multi-agent")
    monkeypatch.setenv("WANDB_API_KEY", "test-wandb-key")
    with patch("weave.init") as mock_init, patch("weave.op", return_value=lambda fn: fn) as mock_op:
        assert configure_weave() is True
        mock_init.assert_called_once_with("sports-gm-multi-agent")
        assert _add(4, 5) == 9
        mock_op.assert_called_once()
    configure_weave.cache_clear()
