from __future__ import annotations

import errno
import json
import logging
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


class _TempMetadata:
    """Records fchmod/fchown/fsync on the temp file, and reports a foreign group for it so fchown runs."""

    def __init__(self, monkeypatch, *, fail_fchown: bool = False) -> None:
        import threading

        self.calls: list[str] = []
        self.temp_fds: set[int] = set()
        me = threading.get_ident()  # threads left by other tests also call os.*: never record theirs
        real_open, real_fstat = os.open, os.fstat
        real_fchmod, real_fchown, real_fsync = os.fchmod, os.fchown, os.fsync

        def mine() -> bool:
            return threading.get_ident() == me

        def opener(path, flags, mode=0o777, *, dir_fd=None):
            fd = real_open(path, flags, mode, dir_fd=dir_fd)
            if mine() and str(path).endswith(".tmp"):
                self.temp_fds.add(fd)
            return fd

        def fstat(fd):
            info = real_fstat(fd)
            if mine() and fd in self.temp_fds:
                return type("Info", (), {"st_gid": info.st_gid + 1, "st_mode": info.st_mode})()
            return info

        def fchmod(fd, mode):
            if mine():
                self.calls.append("fchmod" if fd in self.temp_fds else "fchmod-other")
            real_fchmod(fd, mode)

        def fchown(fd, uid, gid):
            if not mine():
                return real_fchown(fd, uid, gid)
            self.calls.append("fchown")
            if fail_fchown:
                raise PermissionError(errno.EPERM, "Operation not permitted")
            return real_fchown(fd, uid, gid)  # the target's own group: the test cannot rely on a second one

        def fsync(fd):
            if mine():
                self.calls.append("fsync-temp" if fd in self.temp_fds else "fsync-dir")
            real_fsync(fd)

        for name, fn in (("open", opener), ("fstat", fstat), ("fchmod", fchmod), ("fchown", fchown), ("fsync", fsync)):
            monkeypatch.setattr(os, name, fn)


def test_temp_metadata_is_set_before_the_one_fsync(tmp_path: Path, monkeypatch) -> None:
    """Review N4: mode and group are copied first, then one fsync covers data and metadata, then the dir."""
    f = live(tmp_path)
    old = f.read()
    recorder = _TempMetadata(monkeypatch)
    assert f.replace(b'{"a":2}\n', expected_sha256=sha256_hex(old)) is True
    monkeypatch.undo()
    assert recorder.calls == ["fchmod", "fchown", "fsync-temp", "fsync-dir"]
    assert f.read() == b'{"a":2}\n'


def test_a_failed_fchown_leaves_the_old_file_and_no_temp(tmp_path: Path, monkeypatch) -> None:
    """Review N4: the temp file is removed when copying the group fails."""
    f = live(tmp_path)
    old = f.read()
    recorder = _TempMetadata(monkeypatch, fail_fchown=True)
    with pytest.raises(ApplyFileError) as error:
        f.replace(b'{"a":2}\n', expected_sha256=sha256_hex(old))
    monkeypatch.undo()
    assert error.value.code == "file_write_failed" and "fsync-temp" not in recorder.calls
    assert f.read() == old and [p.name for p in f.path.parent.iterdir()] == ["gateway.json"]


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


# --- review fixes (I1-I4 and minors) ---------------------------------------------------------


def test_clock_stepping_backwards_never_prunes_the_new_revision(tmp_path: Path) -> None:
    history = History(tmp_path / "state")
    for i in range(20):
        history.save(f'{{"n":{i}}}\n'.encode(), now_ms=9_000_000_000_000 + i)
    new_id = history.save(b'{"new":true}\n', now_ms=1_000)  # the clock is far behind every stored revision
    assert history.load(new_id) == b'{"new":true}\n'
    kept = history.list()
    assert len(kept) == 20 and kept[0].history_id == new_id  # newest id is the newest save
    again = history.save(b'{"newer":true}\n', now_ms=1_001)
    assert {e.history_id for e in history.list()} >= {new_id, again}


def test_prune_never_deletes_the_given_id_even_when_it_sorts_last(tmp_path: Path) -> None:
    """U3 fixes 1-2 review N3: the revision must be one `list()` accepts, or the guard is never exercised."""
    history = History(tmp_path / "state")
    for i in range(25):
        history.save(f'{{"n":{i}}}\n'.encode(), now_ms=1_000_000 + i)
    data = b'{"x":1}\n'
    oldest_id = f"0000000000001-{sha256_hex(data)[:12]}"  # hash-valid, and older than every other revision
    (history._dir / f"{oldest_id}.json").write_bytes(data)
    assert history.list()[-1].history_id == oldest_id and len(history.list()) == 21
    history._prune(oldest_id)
    kept = [e.history_id for e in history.list()]
    assert oldest_id in kept and len(kept) == 20


def _fill(history: History, count: int) -> list[str]:
    return [history.save(f'{{"n":{i}}}\n'.encode(), now_ms=1_000_000 + i) for i in range(count)]


def test_prune_never_deletes_the_revision_applied_json_names(tmp_path: Path) -> None:
    """Task 4 review I3: `applied.json.history_id` must always exist."""
    state = tmp_path / "state"
    history = History(state)
    ids = _fill(history, 20)
    oldest = ids[0]
    write_applied(state, Applied(3, sha256_hex(history.load(oldest)), oldest, 1, 1, "ok"))
    for i in range(5):
        history.save(f'{{"later":{i}}}\n'.encode(), now_ms=2_000_000 + i)
    kept = [e.history_id for e in history.list()]
    assert oldest in kept and len(kept) == 20  # protected revisions count towards the retention


def test_save_never_prunes_the_revisions_it_is_asked_to_protect(tmp_path: Path) -> None:
    """Task 4 review I3: the revision an `inconsistent` result names (the previous one) survives the save."""
    history = History(tmp_path / "state")
    ids = _fill(history, 20)
    history.save(b'{"new":true}\n', now_ms=3_000_000, protect={ids[0], None})
    kept = [e.history_id for e in history.list()]
    assert ids[0] in kept and ids[1] not in kept and len(kept) == 20


def test_history_floor_is_five_even_when_asked_for_fewer(tmp_path: Path) -> None:
    history = History(tmp_path / "state", keep=1)
    for i in range(12):
        history.save(f'{{"n":{i}}}\n'.encode(), now_ms=1_000 + i)
    assert len(history.list()) == 5


def test_history_write_is_atomic_and_a_failure_leaves_nothing(tmp_path: Path, monkeypatch) -> None:
    history = History(tmp_path / "state")
    real_fsync = os.fsync

    def boom(fd):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "fsync", boom)
    with pytest.raises(ApplyFileError) as error:
        history.save(b'{"a":1}\n', now_ms=1_000)
    monkeypatch.setattr(os, "fsync", real_fsync)
    assert error.value.code == "file_write_failed" and str(history._dir) not in str(error.value)
    assert list(history._dir.iterdir()) == []  # no partial revision, no temp
    assert history.list() == []


def test_truncated_history_file_does_not_count_or_dedup(tmp_path: Path) -> None:
    history = History(tmp_path / "state")
    good = history.save(b'{"a":1}\n', now_ms=1_000)
    bad_id = "0000000002000-" + "b" * 12
    (history._dir / f"{bad_id}.json").write_bytes(b'{"tru')
    assert [e.history_id for e in history.list()] == [good]
    with pytest.raises(ApplyFileError) as error:
        history.load(bad_id)
    assert error.value.code == "history_corrupt"


def test_history_list_skips_directories_and_symlinks_named_json(tmp_path: Path) -> None:
    history = History(tmp_path / "state")
    good = history.save(b'{"a":1}\n', now_ms=1_000)
    (history._dir / ("0000000003000-" + "c" * 12 + ".json")).mkdir()
    (history._dir / ("0000000004000-" + "d" * 12 + ".json")).symlink_to(tmp_path)
    assert [e.history_id for e in history.list()] == [good]


def test_stale_history_temp_files_are_removed_at_start(tmp_path: Path) -> None:
    history = History(tmp_path / "state")
    stale = history._dir / ".0000000001000-aaaaaaaaaaaa.deadbeef.tmp"
    stale.write_bytes(b"{")
    old = stale.stat().st_mtime - 3600
    os.utime(stale, (old, old))
    History(tmp_path / "state")
    assert not stale.exists()


def test_a_fresh_temp_file_is_left_to_the_save_that_owns_it(tmp_path: Path) -> None:
    """Review N5: a second History on the same dir must not delete a temp file mid-save."""
    history = History(tmp_path / "state")
    fresh = history._dir / ".0000000001000-aaaaaaaaaaaa.feedface.tmp"
    fresh.write_bytes(b"{")
    History(tmp_path / "state")
    assert fresh.exists()


def test_a_fifo_in_the_history_dir_never_blocks(tmp_path: Path) -> None:
    """Review N2: History.load opens with O_NONBLOCK and requires a regular file."""
    import threading

    history = History(tmp_path / "state")
    good = history.save(b'{"a":1}\n', now_ms=1_000)
    fifo_id = "0000000003000-" + "c" * 12
    os.mkfifo(history._dir / f"{fifo_id}.json")
    outcome: dict = {}

    def work() -> None:
        try:
            history.load(fifo_id)
        except ApplyFileError as error:
            outcome["load"] = error.code
        outcome["list"] = [e.history_id for e in history.list()]

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    worker.join(5)
    assert not worker.is_alive(), "History blocked on a FIFO"
    assert outcome == {"load": "history_corrupt", "list": [good]}


def test_history_files_are_private(tmp_path: Path) -> None:
    history = History(tmp_path / "state")
    history_id = history.save(b'{"a":1}\n', now_ms=1_000)
    assert stat.S_IMODE((history._dir / f"{history_id}.json").stat().st_mode) == 0o600


def test_missing_managed_directory_is_a_coded_error_without_the_path(tmp_path: Path) -> None:
    f = LiveFile(tmp_path / "nowhere" / "gateway.json")
    for call in (f.read, lambda: f.replace(b"{}\n", expected_sha256="0" * 64)):
        with pytest.raises(ApplyFileError) as error:
            call()
        assert error.value.code == "live_dir_unavailable"
        assert "nowhere" not in str(error.value)


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_unwritable_managed_directory_is_a_coded_error_without_the_path(tmp_path: Path) -> None:
    f = live(tmp_path)
    old = f.read()
    f.path.parent.chmod(0o500)
    try:
        with pytest.raises(ApplyFileError) as error:
            f.replace(b'{"a":2}\n', expected_sha256=sha256_hex(old))
    finally:
        f.path.parent.chmod(0o700)
    assert error.value.code == "live_dir_unavailable"
    assert "managed" not in str(error.value) and "gateway.json" not in str(error.value)
    assert f.read() == old


def test_other_temp_create_failures_are_file_write_failed(tmp_path: Path, monkeypatch) -> None:
    f = live(tmp_path)
    old = f.read()
    real_open = os.open

    def full_disk(path, flags, mode=0o777, *, dir_fd=None):
        if str(path).endswith(".tmp"):
            raise OSError(errno.ENOSPC, "No space left on device", str(path))
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", full_disk)
    with pytest.raises(ApplyFileError) as error:
        f.replace(b'{"a":2}\n', expected_sha256=sha256_hex(old))
    monkeypatch.undo()
    assert error.value.code == "file_write_failed" and ".tmp" not in str(error.value)


def test_directory_fsync_failure_after_rename_is_not_a_failed_write(tmp_path: Path, monkeypatch, caplog) -> None:
    f = live(tmp_path)
    old = f.read()
    real_fsync = os.fsync
    calls = []

    def fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            calls.append(fd)
            raise OSError(errno.EIO, "Input/output error")
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    with caplog.at_level(logging.WARNING, logger="zaaf_console.apply_file"):
        durable = f.replace(b'{"a":2}\n', expected_sha256=sha256_hex(old))
    monkeypatch.undo()
    assert calls and durable is False
    assert f.read() == b'{"a":2}\n'  # the new bytes are live and the call did not raise
    assert "durability" in caplog.text and "gateway.json" not in caplog.text
    assert f.replace(b'{"a":3}\n', expected_sha256=sha256_hex(b'{"a":2}\n')) is True


def test_ebusy_maps_to_bind_mounted_and_leaves_no_temp(tmp_path: Path, monkeypatch) -> None:
    f = live(tmp_path)
    old = f.read()

    def busy(*args, **kwargs):
        raise OSError(errno.EBUSY, "Device or resource busy")

    monkeypatch.setattr(os, "replace", busy)
    with pytest.raises(ApplyFileError) as error:
        f.replace(b'{"a":2}\n', expected_sha256=sha256_hex(old))
    monkeypatch.undo()
    assert error.value.code == "live_file_bind_mounted"
    assert f.read() == old and [p.name for p in f.path.parent.iterdir()] == ["gateway.json"]


def test_non_regular_live_file_is_refused(tmp_path: Path) -> None:
    f = live(tmp_path)
    f.path.unlink()
    f.path.mkdir()
    for call in (f.read, lambda: f.replace(b"{}\n", expected_sha256="0" * 64)):
        with pytest.raises(ApplyFileError) as error:
            call()
        assert error.value.code == "live_file_not_regular"


def test_fifo_at_the_live_path_does_not_block(tmp_path: Path) -> None:
    f = live(tmp_path)
    f.path.unlink()
    os.mkfifo(f.path)
    with pytest.raises(ApplyFileError) as error:
        f.read()
    assert error.value.code == "live_file_not_regular"


def test_oversized_live_file_and_payload_are_config_too_large(tmp_path: Path) -> None:
    f = live(tmp_path, data=b" " * (MAX_CONFIG_BYTES + 1))
    with pytest.raises(ApplyFileError) as error:
        f.read()
    assert error.value.code == "config_too_large"
    with pytest.raises(ApplyFileError) as error:
        f.replace(b" " * (MAX_CONFIG_BYTES + 1), expected_sha256="0" * 64)
    assert error.value.code == "config_too_large"


GOOD = {
    "seq": 3,
    "sha256": "a" * 64,
    "history_id": "0000000001000-aaaaaaaaaaaa",
    "generation_seen": 7,
    "applied_at_ms": 1000,
    "status": "ok",
}


@pytest.mark.parametrize(
    "change",
    [
        {"sha256": 5},
        {"sha256": "A" * 64},
        {"sha256": "a" * 63},
        {"history_id": "../x"},
        {"history_id": 5},
        {"history_id": "0000000001000-aaaaaaaaaaaa\n"},
        {"generation_seen": "q"},
        {"generation_seen": True},
        {"generation_seen": -1},
        {"applied_at_ms": "z"},
        {"applied_at_ms": -1},
        {"applied_at_ms": 1.5},
        {"seq": True},
        {"seq": -1},
        {"status": "weird"},
    ],
)
def test_read_applied_validates_every_field(tmp_path: Path, change: dict) -> None:
    (tmp_path / "applied.json").write_text(json.dumps({**GOOD, **change}))
    with pytest.raises(ApplyFileError) as error:
        read_applied(tmp_path)
    assert error.value.code == "applied_state_invalid"


def test_read_applied_accepts_null_history_and_generation(tmp_path: Path) -> None:
    (tmp_path / "applied.json").write_text(json.dumps({**GOOD, "history_id": None, "generation_seen": None}))
    assert read_applied(tmp_path) == Applied(3, "a" * 64, None, None, 1000, "ok")


@pytest.mark.parametrize("text", ["[]", "null", '{"seq":1}', "{" , '{"seq":NaN}', "[" * 100_000])
def test_read_applied_rejects_garbage(tmp_path: Path, text: str) -> None:
    (tmp_path / "applied.json").write_text(text)
    with pytest.raises(ApplyFileError) as error:
        read_applied(tmp_path)
    assert error.value.code == "applied_state_invalid"


def test_read_applied_rejects_extra_keys_and_symlinks(tmp_path: Path) -> None:
    (tmp_path / "applied.json").write_text(json.dumps({**GOOD, "extra": 1}))
    with pytest.raises(ApplyFileError):
        read_applied(tmp_path)
    (tmp_path / "applied.json").unlink()
    (tmp_path / "applied.json").symlink_to(tmp_path / "missing.json")  # dangling
    with pytest.raises(ApplyFileError) as error:
        read_applied(tmp_path)
    assert error.value.code == "applied_state_invalid"


def test_write_applied_refuses_a_record_read_would_reject(tmp_path: Path) -> None:
    with pytest.raises(ApplyFileError) as error:
        write_applied(tmp_path, Applied(-1, "a" * 64, None, None, 0, "ok"))
    assert error.value.code == "applied_state_invalid"
    with pytest.raises(ApplyFileError):
        write_applied(tmp_path, Applied(1, "a" * 64, None, None, 0, "bogus"))
    assert not (tmp_path / "applied.json").exists()
