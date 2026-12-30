"""The controller lists the distributor core's third-party pins, in `pyproject.toml` and in both hash-checked lock files,
because the core is installed with `pip install --no-deps` (its packages come from the controller's own lock)."""

from __future__ import annotations

import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
CORE = HERE.parent / "distributor-core" / "pyproject.toml"


def pins(path: Path) -> dict[str, str]:
    data = tomllib.loads(path.read_text())
    found: dict[str, str] = {}
    for entry in data["project"]["dependencies"]:
        name, _, version = entry.partition("==")
        found[name.split("[")[0]] = version
    return found


def test_every_pin_of_the_core_is_a_pin_of_the_controller() -> None:
    core, host = pins(CORE), pins(HERE / "pyproject.toml")
    assert core, "the core pins something"
    assert {name: host.get(name) for name in core} == core


def test_both_lock_files_list_every_pin_of_the_core_and_the_runtime_lock_has_no_test_package() -> None:
    wanted = pins(CORE)
    for name in ("requirements.lock", "requirements-runtime.lock"):
        lock = "\n" + (HERE / name).read_text()
        for package, version in wanted.items():
            assert f"\n{package}=={version}" in lock, f"{name}: {package}"
    assert "\npytest==" not in "\n" + (HERE / "requirements-runtime.lock").read_text()
