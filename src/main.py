"""FastAPI server exposing health check and multi-agent trade simulation endpoints."""

from __future__ import annotations

from fastapi import FastAPI
from pydantic import BaseModel, Field

from src.graph import build_trade_graph
from src.models import TeamCapSheet, TradeProposal, TradeState
from src.providers.telemetry import configure_telemetry, get_tracer

configure_telemetry()
tracer = get_tracer(__name__)

app = FastAPI(
    title="Multi-Agent Sports GM & Trade Simulator",
    version="0.1.0",
)


class SimulateTradeRequest(BaseModel):
    """Request payload for POST /simulate-trade."""

    proposal: TradeProposal
    team_a_cap_sheet: TeamCapSheet | None = None
    team_b_cap_sheet: TeamCapSheet | None = None
    max_iterations: int = Field(default=3, ge=1, le=3)


@app.get("/health")
def health_check() -> dict[str, str]:
    """Liveness endpoint."""
    return {"status": "ok", "service": "sports-gm-multi-agent"}


@app.post("/simulate-trade", response_model=TradeState)
def simulate_trade(request: SimulateTradeRequest) -> TradeState:
    """Run the bounded LangGraph trade simulation workflow."""
    with tracer.start_as_current_span("api.simulate_trade") as span:
        span.set_attribute("trade.team_a", request.proposal.team_a)
        span.set_attribute("trade.team_b", request.proposal.team_b)

        graph = build_trade_graph()
        initial_state = TradeState(
            proposal=request.proposal,
            team_a_cap_sheet=request.team_a_cap_sheet,
            team_b_cap_sheet=request.team_b_cap_sheet,
            max_iterations=request.max_iterations,
        )
        result = graph.invoke(initial_state)
        return TradeState.model_validate(result)
