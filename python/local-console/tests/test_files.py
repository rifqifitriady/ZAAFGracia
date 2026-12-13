from __future__ import annotations

import stat
from pathlib import Path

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
