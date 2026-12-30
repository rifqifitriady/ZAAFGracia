"""GET /api/runtime/traffic and /traffic/history: live rates (V7) and the hourly history for the load chart."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request

from zaaf_console.api_auth import active_session, services
from zaaf_console.problems import Problem
from zaaf_console.traffic import WINDOWS

router = APIRouter(prefix="/api/runtime", dependencies=[Depends(active_session)])


@router.get("/traffic")
async def traffic(request: Request, window: str = "5m") -> dict[str, Any]:
    if window not in WINDOWS:
        raise Problem(400, "invalid_window", f"window must be one of {', '.join(WINDOWS)}.")
    return await services(request).traffic.summary(window)


MAX_ROUTE_ID = 128


@router.get("/traffic/history")
async def traffic_history(request: Request, route: str | None = None) -> dict[str, Any]:
    if route is not None and not 1 <= len(route) <= MAX_ROUTE_ID:
        raise Problem(400, "invalid_route", f"route must be 1 to {MAX_ROUTE_ID} characters.")
    return await services(request).history.answer(route)
