from __future__ import annotations

import stat
from pathlib import Path

import pytest

from zaaf_console.files import ensure_private_dir, read_json, write_json_private


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_private_dir_is_0700_even_when_it_existed(tmp_path: Path) -> None:
    target = tmp_path / "state"
    target.mkdir(mode=0o755)
    ensure_private_dir(target)
    assert mode(target) == 0o700


def test_json_is_written_0600_and_replaced_atomically(tmp_path: Path) -> None:
    target = tmp_path / "draft.json"
    write_json_private(target, {"a": 1})
    write_json_private(target, {"a": 2})
    assert read_json(target) == {"a": 2}
    assert mode(target) == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["draft.json"]  # no temp files left behind


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_numbers_are_not_written(tmp_path: Path, value: float) -> None:
    target = tmp_path / "draft.json"
    write_json_private(target, {"a": 1})
    with pytest.raises(ValueError, match="Out of range float"):
        write_json_private(target, {"a": value})
    assert read_json(target) == {"a": 1}  # the earlier file is intact
    assert [p.name for p in tmp_path.iterdir()] == ["draft.json"]


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_numbers_are_not_read(tmp_path: Path, constant: str) -> None:
    target = tmp_path / "x.json"
    target.write_text('{"a": ' + constant + "}")
    with pytest.raises(ValueError, match="not allowed"):
        read_json(target)
