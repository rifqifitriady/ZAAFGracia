from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from zaaf_console.apply_file import (
    MAX_CONFIG_BYTES,
    Applied,
    ApplyFileError,
    History,
    LiveFile,
    read_applied,
    serialise,
    sha256_hex,
    write_applied,
)


def live(tmp_path: Path, data: bytes = b'{"a":1}\n', mode: int = 0o640) -> LiveFile:
    managed = tmp_path / "managed"
    managed.mkdir()
    target = managed / "gateway.json"
    target.write_bytes(data)
    target.chmod(mode)
    return LiveFile(target)


def test_serialise_is_deterministic_and_capped() -> None:
    doc = {"b": "é", "a": [1, 2]}
    assert serialise(doc) == serialise(json.loads(json.dumps(doc)))
    assert serialise(doc).endswith(b"\n") and "é".encode() in serialise(doc)
    with pytest.raises(ApplyFileError) as error:
        serialise({"x": "a" * MAX_CONFIG_BYTES})
    assert error.value.code == "config_too_large"
    with pytest.raises(ValueError):
        serialise({"x": float("nan")})


def test_replace_writes_atomically_and_keeps_mode(tmp_path: Path) -> None:
    f = live(tmp_path)
    old = f.read()
    f.replace(b'{"a":2}\n', expected_sha256=sha256_hex(old))
    assert f.read() == b'{"a":2}\n'
    assert stat.S_IMODE(f.path.stat().st_mode) == 0o640
    assert [p.name for p in f.path.parent.iterdir()] == ["gateway.json"]  # no temp left


def test_replace_refuses_outside_edit_and_writes_nothing(tmp_path: Path) -> None:
    f = live(tmp_path)
    expected = sha256_hex(f.read())
    f.path.write_bytes(b'{"edited":true}\n')
    with pytest.raises(ApplyFileError) as error:
        f.replace(b'{"a":2}\n', expected_sha256=expected)
    assert error.value.code == "live_config_drift"
    assert f.read() == b'{"edited":true}\n'
    assert "gateway.json" not in str(error.value)


def test_replace_refuses_symlink_target(tmp_path: Path) -> None:
    f = live(tmp_path)
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_bytes(b"{}\n")
    f.path.unlink()
    f.path.symlink_to(elsewhere)
    with pytest.raises(ApplyFileError) as error:
        f.replace(b'{"a":2}\n', expected_sha256=sha256_hex(b"{}\n"))
    assert error.value.code == "live_file_unreadable"
    assert elsewhere.read_bytes() == b"{}\n"


def test_failed_write_leaves_old_file_and_no_temp(tmp_path: Path, monkeypatch) -> None:
    f = live(tmp_path)
    old = f.read()
    real_replace = os.replace

    def boom(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(ApplyFileError) as error:
        f.replace(b'{"a":2}\n', expected_sha256=sha256_hex(old))
    monkeypatch.setattr(os, "replace", real_replace)
    assert error.value.code == "file_write_failed"
    assert f.read() == old
    assert [p.name for p in f.path.parent.iterdir()] == ["gateway.json"]


def test_history_keeps_newest_twenty_and_dedups(tmp_path: Path) -> None:
    history = History(tmp_path / "state")
    ids = [history.save(f'{{"n":{i}}}\n'.encode(), now_ms=1_000_000 + i) for i in range(25)]
    kept = history.list()
    assert len(kept) == 20
    assert kept[0].history_id == ids[-1]
    assert history.save(b'{"n":24}\n', now_ms=9_999_999) == ids[-1]  # identical bytes: same id
    assert history.load(ids[-1]) == b'{"n":24}\n'
    with pytest.raises(ApplyFileError):
        history.load("../../etc/passwd")
    with pytest.raises(ApplyFileError):
        history.load(ids[0])  # pruned


def test_applied_state_round_trips_and_fails_closed(tmp_path: Path) -> None:
    assert read_applied(tmp_path) is None
    applied = Applied(3, "a" * 64, "0000000001000-aaaaaaaaaaaa", 7, 1000, "ok")
    write_applied(tmp_path, applied)
    assert read_applied(tmp_path) == applied
    assert stat.S_IMODE((tmp_path / "applied.json").stat().st_mode) == 0o600
    (tmp_path / "applied.json").write_text('{"seq": "3"}')
    with pytest.raises(ApplyFileError) as error:
        read_applied(tmp_path)
    assert error.value.code == "applied_state_invalid"
