"""FastAPI server exposing the War-Room UI, health check, and streaming trade simulator."""

from __future__ import annotations

import json
import os
import secrets
import time
from collections import deque
from collections.abc import Iterator
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from threading import Lock

from fastapi import Depends, FastAPI, Header, HTTPException, status
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from src.graph import build_trade_graph
from src.models import TeamCapSheet, TradeProposal, TradeState
from src.providers.telemetry import configure_telemetry, get_tracer

configure_telemetry()
tracer = get_tracer(__name__)

try:
    APP_VERSION = version("sports-gm-multi-agent")
except PackageNotFoundError:
    APP_VERSION = "2.0.0"

STATIC_DIR = Path(__file__).parent / "static"

app = FastAPI(
    title="Multi-Agent Sports GM & Trade Simulator",
    version=APP_VERSION,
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
    """Request payload for POST /simulate-trade and POST /simulate-trade/stream."""

    proposal: TradeProposal
    team_a_cap_sheet: TeamCapSheet | None = None
    team_b_cap_sheet: TeamCapSheet | None = None
    team_c_cap_sheet: TeamCapSheet | None = None
    max_iterations: int = Field(default=3, ge=1, le=3)


def _to_initial_state(request: SimulateTradeRequest) -> TradeState:
    return TradeState(
        proposal=request.proposal,
        team_a_cap_sheet=request.team_a_cap_sheet,
        team_b_cap_sheet=request.team_b_cap_sheet,
        team_c_cap_sheet=request.team_c_cap_sheet,
        max_iterations=request.max_iterations,
    )


@app.get("/", include_in_schema=False)
def war_room_ui() -> FileResponse:
    """Serve the interactive Front Office War-Room UI."""
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/health")
def health_check() -> dict[str, str]:
    """Liveness endpoint."""
    return {"status": "ok", "service": "sports-gm-multi-agent", "version": APP_VERSION}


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
        if request.proposal.team_c:
            span.set_attribute("trade.team_c", request.proposal.team_c)

        graph = build_trade_graph()
        result = graph.invoke(_to_initial_state(request))
        return TradeState.model_validate(result)


@app.post(
    "/simulate-trade/stream",
    dependencies=[Depends(_verify_api_key), Depends(_enforce_rate_limit)],
)
def simulate_trade_stream(request: SimulateTradeRequest) -> StreamingResponse:
    """Stream LangGraph node updates as Server-Sent Events (SSE)."""

    def _event_generator() -> Iterator[str]:
        with tracer.start_as_current_span("api.simulate_trade_stream") as span:
            span.set_attribute("trade.team_a", request.proposal.team_a)
            span.set_attribute("trade.team_b", request.proposal.team_b)

            graph = build_trade_graph()
            state = _to_initial_state(request)
            merged: dict = state.model_dump()

            for chunk in graph.stream(state, stream_mode="updates"):
                for node_name, update in chunk.items():
                    if isinstance(update, dict):
                        merged.update(
                            {
                                k: (
                                    v.model_dump()
                                    if isinstance(v, BaseModel)
                                    else v
                                )
                                for k, v in update.items()
                            }
                        )
                    payload = json.dumps(
                        {"node": node_name, "update": update},
                        default=lambda obj: obj.model_dump() if isinstance(obj, BaseModel) else str(obj),
                    )
                    yield f"event: node_update\ndata: {payload}\n\n"

            final_state = TradeState.model_validate(merged)
            yield f"event: complete\ndata: {final_state.model_dump_json()}\n\n"

    return StreamingResponse(
        _event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
