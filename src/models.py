"""Pydantic v2 schemas for the 2026-27 NBA GM & Trade Simulator."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

ApronStatus = Literal[
    "below_cap",
    "over_cap",
    "above_tax",
    "first_apron",
    "second_apron",
]

TradeStatus = Literal[
    "pending",
    "approved",
    "rejected",
    "needs_revision",
    "max_iterations_reached",
]


class Player(BaseModel):
    """NBA player with live 2026-27 statistics and contract salary."""

    player_id: str = ""
    name: str
    team: str
    position: str = ""
    salary: int = Field(ge=0, description="2026-27 cap hit in USD")
    contract_years_remaining: int = Field(default=1, ge=0)
    ppg: float = Field(default=0.0, ge=0.0)
    rpg: float = Field(default=0.0, ge=0.0)
    apg: float = Field(default=0.0, ge=0.0)
    fg_pct: float = Field(default=0.0, ge=0.0, le=1.0)
    ts_pct: float = Field(default=0.0, ge=0.0, le=1.0)
    per: float | None = None
    games_played: int = Field(default=0, ge=0)
    season: str = "2026-27"
    injury_status: str = "Healthy"
    source: str = "live"


class TeamCapSheet(BaseModel):
    """2026-27 team salary cap sheet and roster assets."""

    team: str
    season: str = "2026-27"
    total_payroll: int = Field(ge=0, description="Total 2026-27 team payroll in USD")
    cap_space: int = Field(
        default=0, description="Remaining cap space below salary cap (0 if over)"
    )
    apron_status: ApronStatus = "below_cap"
    players: list[Player] = Field(default_factory=list)
    draft_picks: list[str] = Field(default_factory=list)
    cash_available: int = Field(default=0, ge=0)
    source: str = "live"


class TradeProposal(BaseModel):
    """Two- or three-team NBA trade proposal."""

    team_a: str
    team_b: str
    team_c: str | None = None
    team_a_outgoing_players: list[Player] = Field(default_factory=list)
    team_b_outgoing_players: list[Player] = Field(default_factory=list)
    team_c_outgoing_players: list[Player] = Field(default_factory=list)
    team_a_outgoing_picks: list[str] = Field(default_factory=list)
    team_b_outgoing_picks: list[str] = Field(default_factory=list)
    team_c_outgoing_picks: list[str] = Field(default_factory=list)
    team_a_outgoing_cash: int = Field(default=0, ge=0)
    team_b_outgoing_cash: int = Field(default=0, ge=0)
    team_c_outgoing_cash: int = Field(default=0, ge=0)
    player_destinations: dict[str, str] = Field(
        default_factory=dict,
        description="Optional mapping of player name -> receiving team for 3-team trades",
    )
    rationale: str = ""


class CapValidationResult(BaseModel):
    """Deterministic 2026-27 CBA salary cap validation outcome."""

    is_legal: bool
    violations: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    team_a_outgoing_salary: int = Field(default=0, ge=0)
    team_a_incoming_salary: int = Field(default=0, ge=0)
    team_a_post_trade_payroll: int = Field(default=0, ge=0)
    team_a_post_trade_apron: ApronStatus = "below_cap"
    team_b_outgoing_salary: int = Field(default=0, ge=0)
    team_b_incoming_salary: int = Field(default=0, ge=0)
    team_b_post_trade_payroll: int = Field(default=0, ge=0)
    team_b_post_trade_apron: ApronStatus = "below_cap"
    team_c_outgoing_salary: int = Field(default=0, ge=0)
    team_c_incoming_salary: int = Field(default=0, ge=0)
    team_c_post_trade_payroll: int = Field(default=0, ge=0)
    team_c_post_trade_apron: ApronStatus = "below_cap"
    summary: str = ""


class TradeState(BaseModel):
    """LangGraph workflow state with bounded autonomy (max_iterations <= 3)."""

    proposal: TradeProposal | None = None
    team_a_cap_sheet: TeamCapSheet | None = None
    team_b_cap_sheet: TeamCapSheet | None = None
    team_c_cap_sheet: TeamCapSheet | None = None
    cap_validation: CapValidationResult | None = None
    gm_notes: list[str] = Field(default_factory=list)
    coach_notes: list[str] = Field(default_factory=list)
    news_context: list[str] = Field(default_factory=list)
    iteration: int = Field(default=0, ge=0)
    max_iterations: int = Field(default=3, ge=1, le=3)
    status: TradeStatus = "pending"
    final_summary: str = ""
