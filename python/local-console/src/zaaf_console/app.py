"""FastAPI application factory: auth and console APIs plus the built web console on one origin."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from argon2 import PasswordHasher
from fastapi import FastAPI
from fastapi.responses import FileResponse

from zaaf_console.api_auth import router as auth_router
from zaaf_console.api_console import router as console_router
from zaaf_console.api_traffic import router as traffic_router
from zaaf_console.auth_store import AuthStore
from zaaf_console.drafts import DraftStore
from zaaf_console.files import ensure_private_dir
from zaaf_console.gatewayd import GatewaydRunner
from zaaf_console.problems import Problem, install_problem_handlers
from zaaf_console.security import install_local_security
from zaaf_console.sessions import SessionStore
from zaaf_console.throttle import LoginThrottle
from zaaf_console.traffic import TrafficCollector


@dataclass(frozen=True)
class Settings:
    config_path: Path
    base: dict[str, Any]
    gatewayd: Path
    state_dir: Path
    port: int
    static_dir: Path | None


@dataclass(frozen=True)
class Services:
    settings: Settings
    auth: AuthStore
    sessions: SessionStore
    throttle: LoginThrottle
    drafts: DraftStore
    gatewayd: GatewaydRunner
    traffic: TrafficCollector


def _metrics_address(document: dict[str, Any]) -> str | None:
    telemetry = document.get("spec", {}).get("telemetry")
    address = telemetry.get("metrics_address") if isinstance(telemetry, dict) else None
    return address if isinstance(address, str) else None


def create_app(
    settings: Settings,
    *,
    hasher: PasswordHasher | None = None,
    clock: Callable[[], float] | None = None,
    gatewayd: GatewaydRunner | None = None,
    traffic_fetch: Callable[[str, int], Awaitable[str]] | None = None,
) -> FastAPI:
    ensure_private_dir(settings.state_dir)
    # One injected clock drives both stores in tests. By default sessions use the wall clock (they must keep
    # expiring while the machine sleeps) and the lockout uses the monotonic clock.
    sessions = SessionStore(clock) if clock else SessionStore()
    throttle = LoginThrottle(clock) if clock else LoginThrottle()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        yield
        await app.state.services.traffic.stop()  # the poller ends with the app, not by accident

    app = FastAPI(title="ZAAF Gracia local console", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.services = Services(
        settings=settings,
        auth=AuthStore.open(settings.state_dir, hasher),
        sessions=sessions,
        throttle=throttle,
        drafts=DraftStore.open(settings.state_dir, settings.base),
        gatewayd=gatewayd or GatewaydRunner(settings.gatewayd),
        traffic=TrafficCollector(lambda: _metrics_address(settings.base), **({"fetch": traffic_fetch} if traffic_fetch else {})),
    )
    install_problem_handlers(app)
    install_local_security(app, settings.port)
    app.include_router(auth_router)
    app.include_router(console_router)
    app.include_router(traffic_router)
    _mount_console(app, settings.static_dir)
    return app


def _mount_console(app: FastAPI, static_dir: Path | None) -> None:
    """Serves the built SPA. Unknown non-API paths get index.html; /api/* never falls back."""
    root = static_dir.resolve() if static_dir is not None else None

    @app.get("/{path:path}", include_in_schema=False)
    async def console(path: str) -> FileResponse:
        if path == "api" or path.startswith("api/"):
            raise Problem(404, "not_found", "Not Found")
        if root is None or not (root / "index.html").is_file():
            raise Problem(503, "console_not_built", "The web console is not built. Run `pnpm build` in apps/web-console.")
        try:
            candidate = (root / path).resolve()
            if path and candidate.is_relative_to(root) and candidate.is_file():
                if candidate == root / "index.html":  # the entry point must never be cached, same as the fallback
                    return FileResponse(candidate, headers={"Cache-Control": "no-store"})
                return FileResponse(candidate)
        except (OSError, ValueError):  # NUL byte or an over-long name: not a file, so the SPA answers
            pass
        return FileResponse(root / "index.html", headers={"Cache-Control": "no-store"})
