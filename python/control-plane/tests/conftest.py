from __future__ import annotations

import os
import stat
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
EXAMPLE_CONFIG = REPO_ROOT / "examples" / "standalone" / "gateway.json"


# --- gatewayd ------------------------------------------------------------------------------------


@pytest.fixture
def gatewayd_bin() -> Path:
    """The real gatewayd release binary: $ZAAF_GATEWAYD or target/release/gatewayd."""
    path = Path(os.environ.get("ZAAF_GATEWAYD", REPO_ROOT / "target" / "release" / "gatewayd"))
    if not path.is_file():
        pytest.fail(f"gatewayd not found at {path}; run `cargo build --release --locked -p gatewayd` or set ZAAF_GATEWAYD", pytrace=False)
    return path


@pytest.fixture
def fake_gatewayd(tmp_path: Path) -> Callable[[str], Path]:
    """Writes an executable Python script that stands in for gatewayd. `--version` prints
    "gatewayd fake"; anything else runs `body`."""

    def make(body: str) -> Path:
        script = tmp_path / f"fake-gatewayd-{len(list(tmp_path.glob('fake-gatewayd-*')))}"
        script.write_text(
            f"#!{sys.executable}\nimport json, os, sys, time\n"
            "if sys.argv[1:] == ['--version']:\n    print('gatewayd fake')\n    sys.exit(0)\n"
            f"{body}\n"
        )
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
        return script

    return make
