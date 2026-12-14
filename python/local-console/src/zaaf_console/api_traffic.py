"""GET /api/runtime/traffic: live request rates, error ratios and p95 from gatewayd's /metrics (V7)."""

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
