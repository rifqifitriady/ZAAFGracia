from __future__ import annotations

import os
import stat
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from argon2 import PasswordHasher

REPO_ROOT = Path(__file__).resolve().parents[3]
EXAMPLE_CONFIG = REPO_ROOT / "examples" / "standalone" / "gateway.json"
PORT = 8090
BASE_URL = f"http://127.0.0.1:{PORT}"
CSRF = {"X-ZAAF-Console": "1"}
NEW_PASSWORD = "correct horse battery"

# Cheap argon2id parameters so tests stay fast; production uses the library defaults.
FAST_HASHER = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def gatewayd_bin() -> Path:
    """The real gatewayd release binary: $ZAAF_GATEWAYD or target/release/gatewayd."""
    path = Path(os.environ.get("ZAAF_GATEWAYD", REPO_ROOT / "target" / "release" / "gatewayd"))
    if not path.is_file():
        pytest.fail(f"gatewayd not found at {path}; run `cargo build --release -p gatewayd` or set ZAAF_GATEWAYD")
    return path


@pytest.fixture
def fake_gatewayd(tmp_path: Path) -> Callable[[str], Path]:
    """Writes an executable Python script that stands in for gatewayd and returns its path."""

    def make(body: str) -> Path:
        script = tmp_path / f"fake-gatewayd-{len(list(tmp_path.glob('fake-gatewayd-*')))}"
        script.write_text(f"#!{sys.executable}\nimport json, os, sys, time\n{body}\n")
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        return script

    return make


@pytest.fixture
def make_client(tmp_path: Path, gatewayd_bin: Path, clock: FakeClock):
    """Builds the app on a fresh state dir and returns a TestClient that talks to 127.0.0.1:8090."""
    from fastapi.testclient import TestClient

    from zaaf_console.app import Settings, create_app
    from zaaf_console.drafts import load_base
    from zaaf_console.gatewayd import GatewaydRunner

    def make(*, gatewayd: GatewaydRunner | None = None, static_dir: Path | None = None) -> TestClient:
        settings = Settings(
            config_path=EXAMPLE_CONFIG,
            base=load_base(EXAMPLE_CONFIG),
            gatewayd=gatewayd_bin,
            state_dir=tmp_path / "state",
            port=PORT,
            static_dir=static_dir,
        )
        app = create_app(settings, hasher=FAST_HASHER, clock=clock, gatewayd=gatewayd)
        return TestClient(app, base_url=BASE_URL)

    return make


def sign_in(client, password: str = "admin123"):
    return client.post("/api/auth/login", json={"username": "admin", "password": password}, headers=CSRF)


def sign_in_and_change_password(client) -> None:
    """Signs in with the default password and replaces it, leaving an active session."""
    assert sign_in(client).status_code == 200
    response = client.post(
        "/api/auth/password",
        json={"current_password": "admin123", "new_password": NEW_PASSWORD},
        headers=CSRF,
    )
    assert response.status_code == 200
