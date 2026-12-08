"""FastAPI server exposing health check and multi-agent trade simulation endpoints."""

from __future__ import annotations

import os
import secrets
import time
from collections import deque
from threading import Lock

from fastapi import Depends, FastAPI, Header, HTTPException, status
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

_RATE_LIMIT_WINDOW_SECONDS = 60.0
_request_timestamps: deque[float] = deque()
_rate_lock = Lock()


def _verify_api_key(x_api_key: str | None = Header(default=None)) -> None:
    """Enforce X-API-Key header when API_KEY env var is configured."""
    expected_key = os.getenv("API_KEY")
    if not expected_key:
        return
    if not x_api_key or not secrets.compare_digest(x_api_key, expected_key):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing X-API-Key header.",
        )


def _enforce_rate_limit() -> None:
    """Enforce a per-instance sliding-window rate limit on trade simulations."""
    limit_raw = os.getenv("RATE_LIMIT_RPM", "20")
    try:
        max_rpm = int(limit_raw)
    except ValueError:
        max_rpm = 20
    if max_rpm <= 0:
        return

    now = time.monotonic()
    cutoff = now - _RATE_LIMIT_WINDOW_SECONDS
    with _rate_lock:
        while _request_timestamps and _request_timestamps[0] <= cutoff:
            _request_timestamps.popleft()
        if len(_request_timestamps) >= max_rpm:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Rate limit exceeded; please retry shortly.",
            )
        _request_timestamps.append(now)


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


@app.post(
    "/simulate-trade",
    response_model=TradeState,
    dependencies=[Depends(_verify_api_key), Depends(_enforce_rate_limit)],
)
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
