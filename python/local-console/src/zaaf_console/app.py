"""FastAPI application factory: auth and console APIs plus the built web console on one origin."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from argon2 import PasswordHasher
from fastapi import FastAPI

from zaaf_console.api_auth import router as auth_router
from zaaf_console.auth_store import AuthStore
from zaaf_console.drafts import DraftStore
from zaaf_console.files import ensure_private_dir
from zaaf_console.gatewayd import GatewaydRunner
from zaaf_console.problems import install_problem_handlers
from zaaf_console.security import install_local_security
from zaaf_console.sessions import SessionStore
from zaaf_console.throttle import LoginThrottle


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


def create_app(
    settings: Settings,
    *,
    hasher: PasswordHasher | None = None,
    clock: Callable[[], float] | None = None,
    gatewayd: GatewaydRunner | None = None,
) -> FastAPI:
    ensure_private_dir(settings.state_dir)
    # One injected clock drives both stores in tests. By default sessions use the wall clock (they must keep
    # expiring while the machine sleeps) and the lockout uses the monotonic clock.
    sessions = SessionStore(clock) if clock else SessionStore()
    throttle = LoginThrottle(clock) if clock else LoginThrottle()
    app = FastAPI(title="ZAAF Gracia local console", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.services = Services(
        settings=settings,
        auth=AuthStore.open(settings.state_dir, hasher),
        sessions=sessions,
        throttle=throttle,
        drafts=DraftStore.open(settings.state_dir, settings.base),
        gatewayd=gatewayd or GatewaydRunner(settings.gatewayd),
    )
    install_problem_handlers(app)
    install_local_security(app, settings.port)
    app.include_router(auth_router)
    return app
