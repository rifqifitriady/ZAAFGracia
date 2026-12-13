from __future__ import annotations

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
