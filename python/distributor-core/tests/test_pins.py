"""The core and the control plane list the same third-party pins, so the host's hash-checked lock file
is the source of the core's dependencies too (the core is installed with `pip install --no-deps`)."""

from __future__ import annotations

import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
CONTROL_PLANE = HERE.parent / "control-plane" / "pyproject.toml"


def pins(path: Path) -> dict[str, str]:
    data = tomllib.loads(path.read_text())
    found: dict[str, str] = {}
    for entry in data["project"]["dependencies"] + data["project"]["optional-dependencies"].get("codegen", []):
        name, _, version = entry.partition("==")
        found[name.split("[")[0]] = version
    return found


def test_every_pin_of_the_core_is_a_pin_of_the_control_plane() -> None:
    core, host = pins(HERE / "pyproject.toml"), pins(CONTROL_PLANE)
    assert core, "the core pins something"
    assert {name: host.get(name) for name in core} == core


def test_the_control_plane_lock_file_lists_every_pin_of_the_core() -> None:
    lock = (HERE.parent / "control-plane" / "requirements.lock").read_text()
    for name, version in pins(HERE / "pyproject.toml").items():
        assert f"\n{name}=={version}" in "\n" + lock, name
