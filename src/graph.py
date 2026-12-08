"""LangGraph multi-agent trade simulation workflow with bounded autonomy."""

from __future__ import annotations

from typing import Any, Literal

from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.graph import END, START, StateGraph

from src.models import TeamCapSheet, TradeProposal, TradeState
from src.providers.llm import get_llm
from src.providers.telemetry import get_tracer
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


def scouting_node(state: TradeState) -> dict[str, Any]:
    """Fetch live 2026-27 player stats, team cap sheets, and trade/injury news."""
    with tracer.start_as_current_span("graph.scouting_node") as span:
        proposal = state.proposal
        if proposal is None:
            return {"news_context": ["No trade proposal provided."]}

        span.set_attribute("trade.team_a", proposal.team_a)
        span.set_attribute("trade.team_b", proposal.team_b)

        team_a_cap = state.team_a_cap_sheet or fetch_team_cap_sheet(proposal.team_a)
        team_b_cap = state.team_b_cap_sheet or fetch_team_cap_sheet(proposal.team_b)

        enriched_a = []
        for player in proposal.team_a_outgoing_players:
            if player.ppg == 0.0 and player.games_played == 0:
                live = fetch_player_stats(player.name)
                enriched_a.append(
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
                enriched_a.append(player)

        enriched_b = []
        for player in proposal.team_b_outgoing_players:
            if player.ppg == 0.0 and player.games_played == 0:
                live = fetch_player_stats(player.name)
                enriched_b.append(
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
                enriched_b.append(player)

        updated_proposal = proposal.model_copy(
            update={
                "team_a_outgoing_players": enriched_a,
                "team_b_outgoing_players": enriched_b,
            }
        )

        news_items = fetch_trade_injury_news(
            f"{proposal.team_a} {proposal.team_b} NBA trade injury 2026"
        )
        news_context = [
            f"{item['title']}: {item['body']}" for item in news_items if item.get("title")
        ] or ["No breaking trade or injury news returned."]

        return {
            "proposal": updated_proposal,
            "team_a_cap_sheet": team_a_cap,
            "team_b_cap_sheet": team_b_cap,
            "news_context": news_context,
        }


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


def _revise_illegal_proposal(
    proposal: TradeProposal,
    team_a_cap: TeamCapSheet | None,
    team_b_cap: TeamCapSheet | None,
) -> TradeProposal:
    """Apply deterministic CBA-compliant repairs when a proposal fails cap validation."""
    updates: dict[str, Any] = {}

    if team_a_cap and team_a_cap.total_payroll >= SECOND_APRON_2026_27:
        if proposal.team_a_outgoing_cash > 0:
            updates["team_a_outgoing_cash"] = 0
        filtered_picks_a = [
            p for p in proposal.team_a_outgoing_picks if not _is_restricted_second_apron_pick(p)
        ]
        if len(filtered_picks_a) != len(proposal.team_a_outgoing_picks):
            updates["team_a_outgoing_picks"] = filtered_picks_a
        if len(proposal.team_a_outgoing_players) > 1:
            top_a = max(proposal.team_a_outgoing_players, key=lambda p: p.salary)
            updates["team_a_outgoing_players"] = [top_a]

    if team_b_cap and team_b_cap.total_payroll >= SECOND_APRON_2026_27:
        if proposal.team_b_outgoing_cash > 0:
            updates["team_b_outgoing_cash"] = 0
        filtered_picks_b = [
            p for p in proposal.team_b_outgoing_picks if not _is_restricted_second_apron_pick(p)
        ]
        if len(filtered_picks_b) != len(proposal.team_b_outgoing_picks):
            updates["team_b_outgoing_picks"] = filtered_picks_b
        if len(proposal.team_b_outgoing_players) > 1:
            top_b = max(proposal.team_b_outgoing_players, key=lambda p: p.salary)
            updates["team_b_outgoing_players"] = [top_b]

    return proposal.model_copy(update=updates) if updates else proposal


def gm_node(state: TradeState) -> dict[str, Any]:
    """Rebuild/Asset-Management GM agent evaluating cap flexibility and revising illegal deals."""
    with tracer.start_as_current_span("graph.gm_node") as span:
        next_iteration = state.iteration + 1
        span.set_attribute("trade.iteration", next_iteration)

        proposal = state.proposal
        if proposal is not None and state.cap_validation and not state.cap_validation.is_legal:
            proposal = _revise_illegal_proposal(
                proposal, state.team_a_cap_sheet, state.team_b_cap_sheet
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

        result = validate_trade(proposal, team_a_cap, team_b_cap)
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
