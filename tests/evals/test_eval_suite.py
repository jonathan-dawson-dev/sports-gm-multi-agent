"""Automated v2.0 evaluation suite for CBA repair rate, Stepien Rule, and streaming."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from src.graph import build_trade_graph
from src.main import app
from src.models import Player, TeamCapSheet, TradeProposal, TradeState


def _mock_llm(text: str = "Eval note.") -> MagicMock:
    m = MagicMock()
    m.invoke.return_value = AIMessage(content=text)
    return m


def test_eval_gm_repair_convergence_across_violation_types() -> None:
    """Measure GM auto-repair convergence across Second Apron, Stepien, and salary-gap cases."""
    cases = [
        # 1. Second Apron cash + 2033 swap
        TradeState(
            proposal=TradeProposal(
                team_a="BOS",
                team_b="UTA",
                team_a_outgoing_players=[Player(name="P1", team="BOS", salary=22_000_000, ppg=15, games_played=20)],
                team_b_outgoing_players=[Player(name="P2", team="UTA", salary=18_000_000, ppg=15, games_played=20)],
                team_a_outgoing_cash=500_000,
                team_a_outgoing_picks=["2033 1st Round Swap"],
            ),
            team_a_cap_sheet=TeamCapSheet(team="BOS", total_payroll=225_000_000, apron_status="second_apron"),
            team_b_cap_sheet=TeamCapSheet(team="UTA", total_payroll=140_000_000, apron_status="below_cap"),
        ),
        # 2. Stepien consecutive 1st-round picks
        TradeState(
            proposal=TradeProposal(
                team_a="NYK",
                team_b="DET",
                team_a_outgoing_players=[Player(name="A", team="NYK", salary=15_000_000, ppg=12, games_played=20)],
                team_b_outgoing_players=[Player(name="B", team="DET", salary=15_000_000, ppg=12, games_played=20)],
                team_a_outgoing_picks=["2028 1st Round", "2029 1st Round"],
            ),
            team_a_cap_sheet=TeamCapSheet(team="NYK", total_payroll=190_000_000, apron_status="over_cap"),
            team_b_cap_sheet=TeamCapSheet(team="DET", total_payroll=145_000_000, apron_status="below_cap"),
        ),
        # 3. First Apron salary gap repaired by adding roster filler from TeamCapSheet.players
        TradeState(
            proposal=TradeProposal(
                team_a="PHX",
                team_b="CHI",
                team_a_outgoing_players=[Player(name="Starter", team="PHX", salary=15_000_000, ppg=14, games_played=20)],
                team_b_outgoing_players=[Player(name="Star", team="CHI", salary=21_000_000, ppg=22, games_played=20)],
            ),
            team_a_cap_sheet=TeamCapSheet(
                team="PHX",
                total_payroll=212_000_000,
                apron_status="first_apron",
                players=[Player(name="Filler", team="PHX", salary=7_000_000, ppg=6, games_played=20)],
            ),
            team_b_cap_sheet=TeamCapSheet(team="CHI", total_payroll=155_000_000, apron_status="below_cap"),
        ),
    ]

    approved = 0
    with (
        patch("src.graph.fetch_trade_injury_news", return_value=[]),
        patch("src.graph.get_llm", return_value=_mock_llm()),
    ):
        graph = build_trade_graph()
        for case in cases:
            res = TradeState.model_validate(graph.invoke(case))
            if res.status == "approved":
                approved += 1

    assert approved == len(cases)


def test_eval_streaming_endpoint_emits_all_nodes_and_complete() -> None:
    """Verify SSE streaming emits node_update events and a final complete TradeState."""
    client = TestClient(app)
    payload = {
        "proposal": {
            "team_a": "LAL",
            "team_b": "CHI",
            "team_c": "UTA",
            "team_a_outgoing_players": [{"name": "Rui", "team": "LAL", "salary": 18_200_000, "ppg": 13, "games_played": 20}],
            "team_b_outgoing_players": [{"name": "Caruso", "team": "CHI", "salary": 18_100_000, "ppg": 11, "games_played": 20}],
            "team_c_outgoing_players": [{"name": "Sexton", "team": "UTA", "salary": 18_350_000, "ppg": 18, "games_played": 20}],
        },
        "team_a_cap_sheet": {"team": "LAL", "total_payroll": 195_000_000, "apron_status": "over_cap"},
        "team_b_cap_sheet": {"team": "CHI", "total_payroll": 160_000_000, "apron_status": "below_cap"},
        "team_c_cap_sheet": {"team": "UTA", "total_payroll": 145_000_000, "apron_status": "below_cap"},
    }

    with (
        patch("src.graph.fetch_trade_injury_news", return_value=[]),
        patch("src.graph.get_llm", return_value=_mock_llm("Stream memo.")),
    ):
        resp = client.post("/simulate-trade/stream", json=payload)

    assert resp.status_code == 200
    assert "text/event-stream" in resp.headers["content-type"]
    text = resp.text
    for expected_node in ("scouting", "coach", "gm", "cap_arbiter", "synthesis"):
        assert f'"node": "{expected_node}"' in text
    assert '"is_legal": true' in text
    assert "event: complete" in text
