from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fake_idp import FakeIdp, SigningKey
from pki import TestCa


class FakeClock:
    """A wall clock the tests move by hand; starts at 1 700 000 000 s."""

    def __init__(self) -> None:
        self.now = 1_700_000_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture(scope="session")
def test_ca(tmp_path_factory: pytest.TempPathFactory) -> TestCa:
    return TestCa(tmp_path_factory.mktemp("pki"))


@pytest.fixture(scope="session")
def rsa_key() -> SigningKey:
    return SigningKey("rsa-1", "RS256")


@pytest.fixture
def idp(test_ca: TestCa, rsa_key: SigningKey) -> Iterator[FakeIdp]:
    server = FakeIdp(test_ca, rsa_key)
    yield server
    server.stop()


@pytest.fixture
def static_dir(tmp_path: Path) -> Path:
    path = tmp_path / "dist"
    (path / "assets").mkdir(parents=True)
    (path / "index.html").write_text("<!doctype html><title>console</title>")
    (path / "assets" / "app.js").write_text("console.log('app')")
    return path
