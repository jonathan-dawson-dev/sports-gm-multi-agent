"""Unit tests for the deterministic 2026-27 NBA CBA cap validator."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from src.models import Player, TeamCapSheet, TradeProposal, TradeState
from src.tools.cap_validator import (
    FIRST_APRON_2026_27,
    LUXURY_TAX_2026_27,
    SALARY_CAP_2026_27,
    SECOND_APRON_2026_27,
    classify_apron_status,
    validate_trade,
)


def _player(name: str, team: str, salary: int) -> Player:
    return Player(name=name, team=team, salary=salary)


def test_classify_apron_status_thresholds() -> None:
    assert classify_apron_status(SALARY_CAP_2026_27) == "below_cap"
    assert classify_apron_status(SALARY_CAP_2026_27 + 1) == "over_cap"
    assert classify_apron_status(LUXURY_TAX_2026_27) == "above_tax"
    assert classify_apron_status(FIRST_APRON_2026_27) == "first_apron"
    assert classify_apron_status(SECOND_APRON_2026_27) == "second_apron"


def test_below_cap_team_absorbs_salary_with_cap_space() -> None:
    team_a = TeamCapSheet(team="SAS", total_payroll=130_000_000, apron_status="below_cap")
    team_b = TeamCapSheet(team="CHI", total_payroll=175_000_000, apron_status="over_cap")

    proposal = TradeProposal(
        team_a="SAS",
        team_b="CHI",
        team_a_outgoing_players=[_player("Player A", "SAS", 5_000_000)],
        team_b_outgoing_players=[_player("Player B", "CHI", 20_000_000)],
    )
    # SAS post-trade: 145M <= 164.961M (legal via cap space); CHI sheds 15M (legal)
    result = validate_trade(proposal, team_a, team_b)
    assert result.is_legal is True
    assert result.violations == []
    assert result.team_a_post_trade_payroll == 145_000_000
    assert result.team_a_post_trade_apron == "below_cap"


def test_over_cap_3_tier_matching() -> None:
    team_a = TeamCapSheet(team="MIA", total_payroll=180_000_000, apron_status="over_cap")
    team_b = TeamCapSheet(team="ATL", total_payroll=180_000_000, apron_status="over_cap")

    # Tier 1 (<= $7.5M): 200% + $250k -> $5M outgoing allows up to $10,250,000
    t1_legal = TradeProposal(
        team_a="MIA",
        team_b="ATL",
        team_a_outgoing_players=[_player("A", "MIA", 5_000_000)],
        team_b_outgoing_players=[_player("B", "ATL", 10_250_000)],
    )
    assert validate_trade(t1_legal, team_a, team_b).is_legal is True

    # Tier 2 ($7.5M - $29M): outgoing + $7.5M -> $10M outgoing allows up to $17,500,000
    t2_legal = TradeProposal(
        team_a="MIA",
        team_b="ATL",
        team_a_outgoing_players=[_player("A", "MIA", 10_000_000)],
        team_b_outgoing_players=[_player("B", "ATL", 17_500_000)],
    )
    assert validate_trade(t2_legal, team_a, team_b).is_legal is True

    # Tier 3 (> $29M): 125% + $250k -> $30M outgoing allows up to $37,750,000
    t3_illegal = TradeProposal(
        team_a="MIA",
        team_b="ATL",
        team_a_outgoing_players=[_player("A", "MIA", 30_000_000)],
        team_b_outgoing_players=[_player("B", "ATL", 37_750_001)],
    )
    result = validate_trade(t3_illegal, team_a, team_b)
    assert result.is_legal is False
    assert any("CBA matching limit" in v for v in result.violations)


def test_first_apron_enforces_100_percent_matching() -> None:
    team_a = TeamCapSheet(team="NYK", total_payroll=FIRST_APRON_2026_27, apron_status="first_apron")
    team_b = TeamCapSheet(team="DET", total_payroll=140_000_000, apron_status="below_cap")

    legal = TradeProposal(
        team_a="NYK",
        team_b="DET",
        team_a_outgoing_players=[_player("A", "NYK", 20_000_000)],
        team_b_outgoing_players=[_player("B", "DET", 20_000_000)],
    )
    assert validate_trade(legal, team_a, team_b).is_legal is True

    illegal = TradeProposal(
        team_a="NYK",
        team_b="DET",
        team_a_outgoing_players=[_player("A", "NYK", 20_000_000)],
        team_b_outgoing_players=[_player("B", "DET", 20_000_001)],
    )
    result = validate_trade(illegal, team_a, team_b)
    assert result.is_legal is False
    assert any("First Apron violation" in v for v in result.violations)


def test_second_apron_bans_aggregation_cash_and_distant_picks() -> None:
    team_a = TeamCapSheet(
        team="BOS", total_payroll=SECOND_APRON_2026_27, apron_status="second_apron"
    )
    team_b = TeamCapSheet(team="UTA", total_payroll=130_000_000, apron_status="below_cap")

    # Aggregating 2 outgoing players is banned
    agg_proposal = TradeProposal(
        team_a="BOS",
        team_b="UTA",
        team_a_outgoing_players=[
            _player("P1", "BOS", 10_000_000),
            _player("P2", "BOS", 10_000_000),
        ],
        team_b_outgoing_players=[_player("Star", "UTA", 18_000_000)],
    )
    agg_result = validate_trade(agg_proposal, team_a, team_b)
    assert agg_result.is_legal is False
    assert any("cannot aggregate multiple outgoing contracts" in v for v in agg_result.violations)

    # Cash + distant pick swap are banned
    cash_pick_proposal = TradeProposal(
        team_a="BOS",
        team_b="UTA",
        team_a_outgoing_players=[_player("P1", "BOS", 20_000_000)],
        team_b_outgoing_players=[_player("P2", "UTA", 18_000_000)],
        team_a_outgoing_cash=1_000_000,
        team_a_outgoing_picks=["2033 1st Round Swap"],
    )
    cp_result = validate_trade(cash_pick_proposal, team_a, team_b)
    assert cp_result.is_legal is False
    assert any("cannot send cash" in v for v in cp_result.violations)
    assert any("distant future picks or pick swaps" in v for v in cp_result.violations)

    # Single-player 1-for-1 within 100% salary without cash/restricted picks is legal
    legal_second_apron = TradeProposal(
        team_a="BOS",
        team_b="UTA",
        team_a_outgoing_players=[_player("P1", "BOS", 20_000_000)],
        team_b_outgoing_players=[_player("P2", "UTA", 18_000_000)],
        team_a_outgoing_picks=["2028 2nd Round"],
    )
    assert validate_trade(legal_second_apron, team_a, team_b).is_legal is True


def test_trade_state_enforces_bounded_autonomy() -> None:
    state = TradeState()
    assert state.max_iterations == 3
    with pytest.raises(ValidationError):
        TradeState(max_iterations=4)


def test_duplicate_self_mismatch_fallback_and_picks_only() -> None:
    team_a = TeamCapSheet(team="LAL", total_payroll=180_000_000, apron_status="over_cap")
    team_b = TeamCapSheet(team="CHI", total_payroll=150_000_000, apron_status="below_cap")

    # Self-trade normalization
    self_trade = TradeProposal(
        team_a="lal",
        team_b=" LAL ",
        team_a_outgoing_picks=["2028 2nd Round"],
    )
    assert any(
        "duplicate team in proposal" in v
        for v in validate_trade(self_trade, team_a, team_a).violations
    )

    # Cap sheet mismatch & fallback rejection
    wrong_cap = TeamCapSheet(team="BOS", total_payroll=150_000_000, source="fallback")
    mismatch_res = validate_trade(
        TradeProposal(team_a="LAL", team_b="CHI", team_a_outgoing_picks=["2028 2nd Round"]),
        team_a,
        wrong_cap,
    )
    assert mismatch_res.is_legal is False
    assert any("Cap sheet mismatch" in v for v in mismatch_res.violations)
    assert any("Unverified cap data" in v for v in mismatch_res.violations)

    # Duplicate player rejected
    dup_res = validate_trade(
        TradeProposal(
            team_a="LAL",
            team_b="CHI",
            team_a_outgoing_players=[
                _player("Rui", "LAL", 10_000_000),
                _player("Rui", "LAL", 10_000_000),
            ],
            team_b_outgoing_players=[_player("Caruso", "CHI", 10_000_000)],
        ),
        team_a,
        team_b,
    )
    assert dup_res.is_legal is False
    assert any("duplicate player" in v for v in dup_res.violations)

    # Picks-only / picks-for-cash trade is legal
    picks_only = TradeProposal(
        team_a="LAL",
        team_b="CHI",
        team_a_outgoing_picks=["2028 2nd Round"],
        team_b_outgoing_cash=500_000,
    )
    assert validate_trade(picks_only, team_a, team_b).is_legal is True


def test_stepien_rule_and_three_team_trade() -> None:
    team_a = TeamCapSheet(team="NYK", total_payroll=190_000_000, apron_status="over_cap")
    team_b = TeamCapSheet(team="DET", total_payroll=145_000_000, apron_status="below_cap")
    team_c = TeamCapSheet(team="UTA", total_payroll=145_000_000, apron_status="below_cap")

    # Consecutive future 1st-round picks violate Stepien Rule
    stepien_bad = TradeProposal(
        team_a="NYK",
        team_b="DET",
        team_a_outgoing_players=[_player("A", "NYK", 15_000_000)],
        team_b_outgoing_players=[_player("B", "DET", 15_000_000)],
        team_a_outgoing_picks=["2028 1st Round", "2029 1st Round"],
    )
    res_bad = validate_trade(stepien_bad, team_a, team_b)
    assert res_bad.is_legal is False
    assert any("Stepien Rule violation" in v for v in res_bad.violations)

    # Non-consecutive 1st-round picks are legal under Stepien Rule
    stepien_ok = TradeProposal(
        team_a="NYK",
        team_b="DET",
        team_a_outgoing_players=[_player("A", "NYK", 15_000_000)],
        team_b_outgoing_players=[_player("B", "DET", 15_000_000)],
        team_a_outgoing_picks=["2028 1st Round", "2030 1st Round"],
    )
    assert validate_trade(stepien_ok, team_a, team_b).is_legal is True

    # 3-team ring trade
    three_team = TradeProposal(
        team_a="NYK",
        team_b="DET",
        team_c="UTA",
        team_a_outgoing_players=[_player("A", "NYK", 15_000_000)],
        team_b_outgoing_players=[_player("B", "DET", 15_000_000)],
        team_c_outgoing_players=[_player("C", "UTA", 15_000_000)],
    )
    three_res = validate_trade(three_team, team_a, team_b, team_c)
    assert three_res.is_legal is True
    assert three_res.team_c_outgoing_salary == 15_000_000
    assert three_res.team_c_incoming_salary == 15_000_000
