"""Run CoreWeave Forge (W&B Weave) evaluation across 2026-27 NBA trade scenarios.

Usage:
    WANDB_API_KEY=... WEAVE_PROJECT=sports-gm-multi-agent uv run python scripts/run_weave_eval.py
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any

import weave
from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.graph import build_trade_graph  # noqa: E402
from src.models import Player, TeamCapSheet, TradeProposal, TradeState  # noqa: E402

load_dotenv()

EVAL_DATASET: list[dict[str, Any]] = [
    {
        "scenario_id": "legal_over_cap_swap",
        "expected_status": "approved",
        "expected_legal": True,
        "state": TradeState(
            proposal=TradeProposal(
                team_a="LAL",
                team_b="CHI",
                team_a_outgoing_players=[
                    Player(name="Rui Hachimura", team="LAL", salary=18_259_259, ppg=13.5, games_played=20)
                ],
                team_b_outgoing_players=[
                    Player(name="Alex Caruso", team="CHI", salary=18_100_000, ppg=10.8, games_played=20)
                ],
                team_a_outgoing_picks=["2028 2nd Round"],
            ),
            team_a_cap_sheet=TeamCapSheet(team="LAL", total_payroll=195_000_000, apron_status="over_cap"),
            team_b_cap_sheet=TeamCapSheet(team="CHI", total_payroll=160_000_000, apron_status="below_cap"),
        ).model_dump(),
    },
    {
        "scenario_id": "second_apron_auto_repair",
        "expected_status": "approved",
        "expected_legal": True,
        "state": TradeState(
            proposal=TradeProposal(
                team_a="BOS",
                team_b="UTA",
                team_a_outgoing_players=[
                    Player(name="Derrick White", team="BOS", salary=28_100_000, ppg=16.2, games_played=22)
                ],
                team_b_outgoing_players=[
                    Player(name="Collin Sexton", team="UTA", salary=18_350_000, ppg=18.4, games_played=21)
                ],
                team_a_outgoing_cash=500_000,
                team_a_outgoing_picks=["2033 1st Round Swap"],
            ),
            team_a_cap_sheet=TeamCapSheet(team="BOS", total_payroll=225_000_000, apron_status="second_apron"),
            team_b_cap_sheet=TeamCapSheet(team="UTA", total_payroll=145_000_000, apron_status="below_cap"),
        ).model_dump(),
    },
    {
        "scenario_id": "stepien_rule_repair",
        "expected_status": "approved",
        "expected_legal": True,
        "state": TradeState(
            proposal=TradeProposal(
                team_a="NYK",
                team_b="DET",
                team_a_outgoing_players=[
                    Player(name="Mitchell Robinson", team="NYK", salary=14_300_000, ppg=6.5, games_played=20)
                ],
                team_b_outgoing_players=[
                    Player(name="Isaiah Stewart", team="DET", salary=15_000_000, ppg=9.2, games_played=20)
                ],
                team_a_outgoing_picks=["2028 1st Round", "2029 1st Round"],
            ),
            team_a_cap_sheet=TeamCapSheet(team="NYK", total_payroll=190_000_000, apron_status="over_cap"),
            team_b_cap_sheet=TeamCapSheet(team="DET", total_payroll=145_000_000, apron_status="below_cap"),
        ).model_dump(),
    },
    {
        "scenario_id": "three_team_blockbuster",
        "expected_status": "approved",
        "expected_legal": True,
        "state": TradeState(
            proposal=TradeProposal(
                team_a="LAL",
                team_b="CHI",
                team_c="UTA",
                team_a_outgoing_players=[
                    Player(name="Rui Hachimura", team="LAL", salary=18_259_259, ppg=13.5, games_played=20)
                ],
                team_b_outgoing_players=[
                    Player(name="Alex Caruso", team="CHI", salary=18_100_000, ppg=10.8, games_played=20)
                ],
                team_c_outgoing_players=[
                    Player(name="Collin Sexton", team="UTA", salary=18_350_000, ppg=18.4, games_played=21)
                ],
            ),
            team_a_cap_sheet=TeamCapSheet(team="LAL", total_payroll=195_000_000, apron_status="over_cap"),
            team_b_cap_sheet=TeamCapSheet(team="CHI", total_payroll=160_000_000, apron_status="below_cap"),
            team_c_cap_sheet=TeamCapSheet(team="UTA", total_payroll=145_000_000, apron_status="below_cap"),
        ).model_dump(),
    },
]


@weave.op()
def cba_legality_match(expected_legal: bool, output: dict[str, Any]) -> dict[str, bool]:
    """Score whether deterministic CBA validation matches expected legality."""
    actual = bool((output.get("cap_validation") or {}).get("is_legal", False))
    return {"cba_legal_match": actual == expected_legal}


@weave.op()
def repair_convergence(expected_status: str, output: dict[str, Any]) -> dict[str, Any]:
    """Score whether the bounded loop converged to the expected status within <= 3 iterations."""
    return {
        "status_match": output.get("status") == expected_status,
        "bounded_iterations": int(output.get("iteration", 0)) <= 3,
    }


@weave.op()
def memo_completeness(output: dict[str, Any]) -> dict[str, bool]:
    """Verify the synthesis model produced a non-empty Executive Memo."""
    memo = str(output.get("final_summary", "")).strip()
    return {"has_memo": len(memo) > 50}


class TradeSimulatorModel(weave.Model):
    """Weave Model wrapper around the compiled LangGraph trade workflow."""

    @weave.op()
    def predict(self, state: dict[str, Any]) -> dict[str, Any]:
        graph = build_trade_graph()
        result = graph.invoke(TradeState.model_validate(state))
        return TradeState.model_validate(result).model_dump()


async def main() -> None:
    project = os.getenv("WEAVE_PROJECT", "sports-gm-multi-agent")
    if not os.getenv("WANDB_API_KEY"):
        print("WANDB_API_KEY is required to publish evaluations to CoreWeave Forge.", file=sys.stderr)
        sys.exit(1)

    weave.init(project)
    evaluation = weave.Evaluation(
        dataset=EVAL_DATASET,
        scorers=[cba_legality_match, repair_convergence, memo_completeness],
    )
    results = await evaluation.evaluate(TradeSimulatorModel())
    print("CoreWeave Forge Evaluation Summary:", results)


if __name__ == "__main__":
    asyncio.run(main())
