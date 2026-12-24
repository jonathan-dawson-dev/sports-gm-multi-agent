"""LangGraph multi-agent trade simulation workflow with bounded autonomy."""

from __future__ import annotations

import re
from typing import Any, Literal

from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.graph import END, START, StateGraph

from src.models import CapValidationResult, Player, TeamCapSheet, TradeProposal, TradeState
from src.providers.llm import get_llm
from src.providers.telemetry import get_tracer, weave_op
from src.tools.cap_validator import (
    SALARY_CAP_2026_27,
    SECOND_APRON_2026_27,
    _is_restricted_second_apron_pick,
    validate_trade,
)
from src.tools.live_data import (
    fetch_player_stats,
    fetch_team_cap_sheet,
    fetch_trade_injury_news,
)

tracer = get_tracer(__name__)


def _extract_text(content: Any) -> str:
    """Normalize string or structured content blocks from chat model responses."""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and "text" in item:
                parts.append(str(item["text"]))
        return "\n".join(parts).strip()
    return str(content).strip()


def _enrich_players(players: list[Player]) -> list[Player]:
    """Enrich players missing live stats via scouting lookup."""
    enriched: list[Player] = []
    for player in players:
        if player.ppg == 0.0 and player.games_played == 0:
            live = fetch_player_stats(player.name)
            enriched.append(
                player.model_copy(
                    update={
                        "ppg": live.ppg,
                        "rpg": live.rpg,
                        "apg": live.apg,
                        "fg_pct": live.fg_pct,
                        "ts_pct": live.ts_pct,
                        "games_played": live.games_played,
                    }
                )
            )
        else:
            enriched.append(player)
    return enriched


@weave_op
def scouting_node(state: TradeState) -> dict[str, Any]:
    """Fetch live 2026-27 player stats, team cap sheets, and trade/injury news."""
    with tracer.start_as_current_span("graph.scouting_node") as span:
        proposal = state.proposal
        if proposal is None:
            return {"news_context": ["No trade proposal provided."]}

        span.set_attribute("trade.team_a", proposal.team_a)
        span.set_attribute("trade.team_b", proposal.team_b)
        if proposal.team_c:
            span.set_attribute("trade.team_c", proposal.team_c)

        team_a_cap = state.team_a_cap_sheet or fetch_team_cap_sheet(proposal.team_a)
        team_b_cap = state.team_b_cap_sheet or fetch_team_cap_sheet(proposal.team_b)
        team_c_cap = state.team_c_cap_sheet
        if proposal.team_c and team_c_cap is None:
            team_c_cap = fetch_team_cap_sheet(proposal.team_c)

        updated_proposal = proposal.model_copy(
            update={
                "team_a_outgoing_players": _enrich_players(proposal.team_a_outgoing_players),
                "team_b_outgoing_players": _enrich_players(proposal.team_b_outgoing_players),
                "team_c_outgoing_players": (
                    _enrich_players(proposal.team_c_outgoing_players)
                    if proposal.team_c
                    else []
                ),
            }
        )

        teams_query = " ".join(
            t for t in [proposal.team_a, proposal.team_b, proposal.team_c] if t
        )
        news_items = fetch_trade_injury_news(f"{teams_query} NBA trade injury 2026")
        news_context = [
            f"{item['title']}: {item['body']}" for item in news_items if item.get("title")
        ] or ["No breaking trade or injury news returned."]

        return {
            "proposal": updated_proposal,
            "team_a_cap_sheet": team_a_cap,
            "team_b_cap_sheet": team_b_cap,
            "team_c_cap_sheet": team_c_cap,
            "news_context": news_context,
        }


@weave_op
def coach_node(state: TradeState) -> dict[str, Any]:
    """Win-Now Coach agent evaluating on-court fit, rotation, and playoff impact."""
    with tracer.start_as_current_span("graph.coach_node") as span:
        span.set_attribute("trade.iteration", state.iteration)
        llm = get_llm(role="worker", thinking_level="low")
        proposal = state.proposal

        prompt = (
            f"Evaluate this 2026-27 NBA trade from a Win-Now Head Coach perspective:\n"
            f"Proposal: {proposal.model_dump_json() if proposal else 'None'}\n"
            f"Recent News: {state.news_context}\n"
            "Focus on immediate rotation fit, spacing, defense, and injury risk in 3-4 sentences."
        )
        response = llm.invoke(
            [
                SystemMessage(
                    content="You are an NBA Win-Now Head Coach. Be direct, tactical, and concise."
                ),
                HumanMessage(content=prompt),
            ]
        )
        note = _extract_text(response.content)
        return {"coach_notes": [*state.coach_notes, note]}


def _strip_stepien_consecutive_picks(picks: list[str]) -> list[str]:
    """Remove consecutive future 1st-round picks to satisfy the Stepien Rule."""
    kept: list[str] = []
    last_first_year: int | None = None
    for pick in picks:
        lowered = pick.lower()
        is_first = ("1st" in lowered or "first" in lowered) and "swap" not in lowered
        if not is_first:
            kept.append(pick)
            continue
        years = [int(y) for y in re.findall(r"\b(20\d{2})\b", pick)]
        if not years:
            kept.append(pick)
            continue
        yr = years[0]
        if last_first_year is not None and abs(yr - last_first_year) == 1:
            continue
        last_first_year = yr
        kept.append(pick)
    return kept


def _repair_team_side(
    team_name: str,
    cap_sheet: TeamCapSheet | None,
    outgoing_players: list[Player],
    outgoing_picks: list[str],
    outgoing_cash: int,
    incoming_salary: int,
    cap_validation: CapValidationResult | None,
) -> tuple[list[Player], list[str], int]:
    """Apply CBA-compliant repairs and salary-matching counter-proposals for one team."""
    players = list(outgoing_players)
    picks = list(outgoing_picks)
    cash = outgoing_cash

    if cap_sheet and cap_sheet.total_payroll >= SECOND_APRON_2026_27:
        cash = 0
        picks = [p for p in picks if not _is_restricted_second_apron_pick(p)]
        if len(players) > 1:
            players = [max(players, key=lambda p: p.salary)]

    picks = _strip_stepien_consecutive_picks(picks)

    # Counter-proposal: add a matching roster filler if salary matching failed and roster is available
    has_salary_violation = bool(
        cap_validation
        and any(
            team_name.upper() in v
            and ("First Apron violation" in v or "Salary matching violation" in v)
            for v in cap_validation.violations
        )
    )
    if (
        has_salary_violation
        and cap_sheet is not None
        and cap_sheet.players
        and cap_sheet.total_payroll < SECOND_APRON_2026_27
    ):
        current_names = {p.name.strip().lower() for p in players}
        outgoing_sum = sum(p.salary for p in players)
        needed = max(0, incoming_salary - outgoing_sum)
        candidates = sorted(
            (p for p in cap_sheet.players if p.name.strip().lower() not in current_names),
            key=lambda p: p.salary,
        )
        for cand in candidates:
            if cand.salary >= needed or cand == candidates[-1]:
                players.append(cand)
                break

    return players, picks, cash


def _revise_illegal_proposal(
    proposal: TradeProposal,
    team_a_cap: TeamCapSheet | None,
    team_b_cap: TeamCapSheet | None,
    team_c_cap: TeamCapSheet | None,
    cap_validation: CapValidationResult | None,
) -> TradeProposal:
    """Apply deterministic CBA-compliant repairs when a proposal fails cap validation."""
    a_players, a_picks, a_cash = _repair_team_side(
        team_name=proposal.team_a,
        cap_sheet=team_a_cap,
        outgoing_players=proposal.team_a_outgoing_players,
        outgoing_picks=proposal.team_a_outgoing_picks,
        outgoing_cash=proposal.team_a_outgoing_cash,
        incoming_salary=cap_validation.team_a_incoming_salary if cap_validation else 0,
        cap_validation=cap_validation,
    )
    b_players, b_picks, b_cash = _repair_team_side(
        team_name=proposal.team_b,
        cap_sheet=team_b_cap,
        outgoing_players=proposal.team_b_outgoing_players,
        outgoing_picks=proposal.team_b_outgoing_picks,
        outgoing_cash=proposal.team_b_outgoing_cash,
        incoming_salary=cap_validation.team_b_incoming_salary if cap_validation else 0,
        cap_validation=cap_validation,
    )

    updates: dict[str, Any] = {
        "team_a_outgoing_players": a_players,
        "team_a_outgoing_picks": a_picks,
        "team_a_outgoing_cash": a_cash,
        "team_b_outgoing_players": b_players,
        "team_b_outgoing_picks": b_picks,
        "team_b_outgoing_cash": b_cash,
    }

    if proposal.team_c:
        c_players, c_picks, c_cash = _repair_team_side(
            team_name=proposal.team_c,
            cap_sheet=team_c_cap,
            outgoing_players=proposal.team_c_outgoing_players,
            outgoing_picks=proposal.team_c_outgoing_picks,
            outgoing_cash=proposal.team_c_outgoing_cash,
            incoming_salary=cap_validation.team_c_incoming_salary if cap_validation else 0,
            cap_validation=cap_validation,
        )
        updates["team_c_outgoing_players"] = c_players
        updates["team_c_outgoing_picks"] = c_picks
        updates["team_c_outgoing_cash"] = c_cash

    return proposal.model_copy(update=updates)


@weave_op
def gm_node(state: TradeState) -> dict[str, Any]:
    """Rebuild/Asset-Management GM agent evaluating cap flexibility and revising illegal deals."""
    with tracer.start_as_current_span("graph.gm_node") as span:
        next_iteration = state.iteration + 1
        span.set_attribute("trade.iteration", next_iteration)

        proposal = state.proposal
        if proposal is not None and state.cap_validation and not state.cap_validation.is_legal:
            proposal = _revise_illegal_proposal(
                proposal,
                state.team_a_cap_sheet,
                state.team_b_cap_sheet,
                state.team_c_cap_sheet,
                state.cap_validation,
            )

        llm = get_llm(role="worker", thinking_level="medium")
        cap_feedback = (
            state.cap_validation.summary if state.cap_validation else "Pending cap validation."
        )

        prompt = (
            f"Iteration {next_iteration}/{state.max_iterations}.\n"
            f"Evaluate this 2026-27 NBA trade as a Rebuild & Cap-Disciplined General Manager:\n"
            f"Proposal: {proposal.model_dump_json() if proposal else 'None'}\n"
            f"Coach Notes: {state.coach_notes[-1] if state.coach_notes else 'None'}\n"
            f"Cap Arbiter Feedback: {cap_feedback}\n"
            "Address draft capital, 2026-27 apron positioning, and any cap violations in 3-4 sentences."
        )
        response = llm.invoke(
            [
                SystemMessage(
                    content=(
                        "You are an NBA General Manager focused on long-term asset value and "
                        "2026-27 CBA cap compliance. Be analytical and concise."
                    )
                ),
                HumanMessage(content=prompt),
            ]
        )
        note = _extract_text(response.content)
        return {
            "proposal": proposal,
            "iteration": next_iteration,
            "gm_notes": [*state.gm_notes, note],
        }


@weave_op
def cap_arbiter_node(state: TradeState) -> dict[str, Any]:
    """Deterministic 2026-27 CBA Cap Arbiter node (no LLM math)."""
    with tracer.start_as_current_span("graph.cap_arbiter_node") as span:
        proposal = state.proposal or TradeProposal(team_a="UNK", team_b="UNK")
        team_a_cap = state.team_a_cap_sheet or TeamCapSheet(
            team=proposal.team_a, total_payroll=SALARY_CAP_2026_27
        )
        team_b_cap = state.team_b_cap_sheet or TeamCapSheet(
            team=proposal.team_b, total_payroll=SALARY_CAP_2026_27
        )
        team_c_cap = state.team_c_cap_sheet
        if proposal.team_c and team_c_cap is None:
            team_c_cap = TeamCapSheet(team=proposal.team_c, total_payroll=SALARY_CAP_2026_27)

        result = validate_trade(proposal, team_a_cap, team_b_cap, team_c_cap)
        span.set_attribute("cap.is_legal", result.is_legal)
        span.set_attribute("trade.iteration", state.iteration)

        if result.is_legal:
            status = "approved"
        elif state.iteration >= state.max_iterations:
            status = "max_iterations_reached"
        else:
            status = "needs_revision"

        return {"cap_validation": result, "status": status}


def route_after_cap_arbiter(state: TradeState) -> Literal["gm", "synthesis"]:
    """Bounce illegal trades back to the GM up to max_iterations; otherwise synthesize."""
    if state.cap_validation and state.cap_validation.is_legal:
        return "synthesis"
    if state.iteration >= state.max_iterations:
        return "synthesis"
    return "gm"


@weave_op
def synthesis_node(state: TradeState) -> dict[str, Any]:
    """Final Synthesis Memo produced by SYNTHESIS_MODEL."""
    with tracer.start_as_current_span("graph.synthesis_node") as span:
        span.set_attribute("trade.status", state.status)
        llm = get_llm(role="synthesis", thinking_level="high")

        cap_summary = state.cap_validation.summary if state.cap_validation else "Not validated."
        prompt = (
            "Write a concise Executive Front Office Trade Memo.\n"
            f"Final Status: {state.status} (Iterations: {state.iteration}/{state.max_iterations})\n"
            f"Deterministic Cap Verdict: {cap_summary}\n"
            f"Coach Assessment: {state.coach_notes[-1] if state.coach_notes else 'N/A'}\n"
            f"GM Assessment: {state.gm_notes[-1] if state.gm_notes else 'N/A'}\n"
            f"Scouting News: {state.news_context}\n"
            "Provide a clear Verdict, Cap Impact, and Basketball Fit summary."
        )
        response = llm.invoke(
            [
                SystemMessage(
                    content="You are the President of Basketball Operations writing the final decision memo."
                ),
                HumanMessage(content=prompt),
            ]
        )
        return {"final_summary": _extract_text(response.content)}


def build_trade_graph():
    """Compile the bounded LangGraph trade simulation workflow."""
    builder = StateGraph(TradeState)

    builder.add_node("scouting", scouting_node)
    builder.add_node("coach", coach_node)
    builder.add_node("gm", gm_node)
    builder.add_node("cap_arbiter", cap_arbiter_node)
    builder.add_node("synthesis", synthesis_node)

    builder.add_edge(START, "scouting")
    builder.add_edge("scouting", "coach")
    builder.add_edge("coach", "gm")
    builder.add_edge("gm", "cap_arbiter")
    builder.add_conditional_edges(
        "cap_arbiter",
        route_after_cap_arbiter,
        {
            "gm": "gm",
            "synthesis": "synthesis",
        },
    )
    builder.add_edge("synthesis", END)

    return builder.compile()
