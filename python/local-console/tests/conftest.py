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
