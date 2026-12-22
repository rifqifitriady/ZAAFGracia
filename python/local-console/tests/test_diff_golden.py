"""The pointer diff of the local console against the golden cases it shares with the managed console."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from zaaf_console.diff import diff

GOLDEN = json.loads((Path(__file__).resolve().parents[3] / "contracts" / "diff" / "golden.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", GOLDEN["cases"], ids=lambda case: case["name"])
def test_diff_matches_the_golden_case(case: dict[str, Any]) -> None:
    assert diff(case["base"], case["draft"]) == case["changes"]
