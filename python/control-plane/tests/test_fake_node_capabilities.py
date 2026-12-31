"""The capability list of the fake node is the list a managed gatewayd sends in `Hello`: the two arrays of
`apps/gatewayd/src/serve.rs`, so a capability added there cannot be missed here."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fake_node import GATEWAYD_CAPABILITIES

SERVE_RS = Path(__file__).resolve().parents[3] / "apps" / "gatewayd" / "src" / "serve.rs"


def rust_array(source: str, name: str) -> list[str]:
    match = re.search(rf"const {name}: \[&str; (\d+)\] = \[(.*?)\];", source, re.DOTALL)
    assert match, f"{name} not found in serve.rs"
    names = re.findall(r'"([a-z0-9_]+)"', match.group(2))
    assert len(names) == int(match.group(1)), f"{name}: the length in the type and the names listed differ"
    return names


@pytest.mark.skipif(not SERVE_RS.is_file(), reason="the Rust sources are not part of this checkout")
def test_the_fake_node_lists_what_a_managed_gatewayd_sends() -> None:
    source = SERVE_RS.read_text()
    expected = rust_array(source, "CAPABILITIES") + rust_array(source, "MANAGED_ONLY_CAPABILITIES")
    assert len(set(expected)) == len(expected)
    assert sorted(GATEWAYD_CAPABILITIES) == sorted(expected)
