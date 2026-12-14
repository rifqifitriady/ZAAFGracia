from __future__ import annotations

import stat
import threading
from pathlib import Path

import pytest

from zaaf_console.audit import RECORD_FIELDS, AuditLog, audit_problems


def test_audit_chain_rotation_and_tamper_detection(tmp_path: Path) -> None:
    clock = iter(range(10_000, 20_000)).__next__
    log = AuditLog(tmp_path, max_bytes=600, keep=3, clock=lambda: float(clock()))
    for i in range(30):
        log.append({"kind": "apply", "state": "active", "operation_id": f"op-{i}"})
    files = sorted(p.name for p in tmp_path.iterdir())
    assert files == ["audit.jsonl", "audit.jsonl.1", "audit.jsonl.2"]
    assert all((tmp_path / name).stat().st_size <= 600 for name in files)
    assert stat.S_IMODE((tmp_path / "audit.jsonl").stat().st_mode) == 0o600
    assert log.verify()
    newest = next(log.records())
    assert newest["operation_id"] == "op-29" and newest["seq"] == 30
    # A reopened log continues the chain.
    again = AuditLog(tmp_path, max_bytes=600, keep=3)
    again.append({"kind": "rollback", "state": "active"})
    assert again.verify() and next(again.records())["seq"] == 31
    # Tampering is detected.
    path = tmp_path / "audit.jsonl.1"
    lines = path.read_bytes().splitlines()
    lines[0] = lines[0].replace(b'"active"', b'"rejected"')
    path.write_bytes(b"\n".join(lines) + b"\n")
    assert not again.verify()


def test_audit_detects_a_deleted_line(tmp_path: Path) -> None:
    log = AuditLog(tmp_path)
    for i in range(5):
        log.append({"kind": "apply", "state": "active", "operation_id": f"op-{i}"})
    path = tmp_path / "audit.jsonl"
    lines = path.read_bytes().splitlines()
    del lines[2]  # every remaining line still hashes correctly; only the chain link breaks
    path.write_bytes(b"\n".join(lines) + b"\n")
    assert not log.verify()


def test_audit_detects_reordered_lines(tmp_path: Path) -> None:
    log = AuditLog(tmp_path)
    for i in range(5):
        log.append({"kind": "apply", "state": "active", "operation_id": f"op-{i}"})
    assert log.verify()
    path = tmp_path / "audit.jsonl"
    lines = path.read_bytes().splitlines()
    lines[1], lines[2] = lines[2], lines[1]  # each line still hashes correctly on its own
    path.write_bytes(b"\n".join(lines) + b"\n")
    assert not log.verify()


def test_audit_reports_a_garbled_line_as_unverified(tmp_path: Path) -> None:
    log = AuditLog(tmp_path)
    log.append({"kind": "apply", "state": "active", "operation_id": "op-0"})
    path = tmp_path / "audit.jsonl"
    path.write_bytes(path.read_bytes() + b"not json\n")
    assert not log.verify()


def test_audit_chain_survives_rotation_boundaries(tmp_path: Path) -> None:
    log = AuditLog(tmp_path, max_bytes=500, keep=4)
    for i in range(12):
        log.append({"kind": "apply", "state": "active", "operation_id": f"op-{i}"})
    assert (tmp_path / "audit.jsonl.1").exists()
    seqs = [r["seq"] for r in log.records()]
    assert seqs == sorted(seqs, reverse=True) and seqs[0] == 12
    # Reordering whole files (swapping the content of two rotated files) breaks the chain.
    one, two = tmp_path / "audit.jsonl.1", tmp_path / "audit.jsonl.2"
    a, b = one.read_bytes(), two.read_bytes()
    one.write_bytes(b)
    two.write_bytes(a)
    assert not log.verify()


def test_query_skips_started_halves_and_pages_by_seq(tmp_path: Path) -> None:
    log = AuditLog(tmp_path)
    for i in range(6):
        log.append({"kind": "apply", "phase": "started", "operation_id": f"op-{i}"})
        log.append({"kind": "apply", "phase": "finished", "state": "active" if i % 2 else "rejected", "operation_id": f"op-{i}"})
    page = log.query(limit=2)
    assert [r["operation_id"] for r in page] == ["op-5", "op-4"]
    assert [r["operation_id"] for r in log.query(limit=2, before=page[-1]["seq"])] == ["op-3", "op-2"]
    assert all(r["state"] == "rejected" for r in log.query(state="rejected"))
    assert log.find_outcome("op-3")["state"] == "active"
    assert log.find_outcome("nope") is None


def test_query_limit_is_clamped_and_kind_filters(tmp_path: Path) -> None:
    log = AuditLog(tmp_path)
    for i in range(210):
        log.append({"kind": "apply" if i % 2 else "rollback", "phase": "finished", "state": "active", "operation_id": f"op-{i}"})
    assert len(log.query(limit=10_000)) == 200
    assert len(log.query(limit=0)) == 1
    assert {r["kind"] for r in log.query(kind="rollback", limit=200)} == {"rollback"}


# --- Task 3 review I1: readers take the append lock ---------------------------------------------


def test_readers_see_a_consistent_log_while_another_thread_appends_and_rotates(tmp_path: Path) -> None:
    log = AuditLog(tmp_path, max_bytes=700, keep=5)
    stop = threading.Event()
    failures: list[str] = []

    def writer() -> None:
        try:
            for i in range(1500):
                log.append({"kind": "apply", "phase": "finished", "state": "active", "operation_id": f"op-{i}"})
        finally:
            stop.set()

    thread = threading.Thread(target=writer)
    thread.start()
    try:
        while not stop.is_set():
            try:
                seqs = [r["seq"] for r in log.records()]
                if len(seqs) != len(set(seqs)) or seqs != sorted(seqs, reverse=True):
                    failures.append("records: duplicated or out of order")
                if seqs and seqs[-1] + len(seqs) - 1 != seqs[0]:
                    failures.append("records: a gap")
                if not log.verify():
                    failures.append("verify: false on a healthy log")
                log.query(limit=200)
                log.find_outcome("op-none")
            except Exception as error:  # noqa: BLE001 - any crash is a failure
                failures.append(f"{type(error).__name__}")
    finally:
        thread.join()
    assert not failures, failures[:5]


# --- Task 3 review I2: two instances on one state dir do not fork the chain ---------------------


def test_a_second_instance_on_the_same_dir_does_not_fork_the_chain(tmp_path: Path) -> None:
    a, b = AuditLog(tmp_path), AuditLog(tmp_path)
    a.append({"kind": "apply", "state": "active"})
    b.append({"kind": "apply", "state": "active"})
    a.append({"kind": "apply", "state": "active"})
    assert [r["seq"] for r in a.records()] == [3, 2, 1]
    assert a.verify() and b.verify()


# --- Task 3 review I3: only the record fields, only short scalar values -------------------------


@pytest.mark.parametrize(
    "record",
    [
        {"kind": "apply", "body": "{}"},  # not a record field
        {"kind": "apply", "password": "x"},
        {"kind": "apply", "session_id": "x"},
        {"kind": "apply", "message": "listener 127.0.0.1:8080 is invalid"},
        {"kind": "apply", "hash": "0" * 64},  # reserved: it would poison the chain
        {"kind": "apply", "seq": 7},
        {"kind": "apply", "code": "x" * 10_000},  # a long string carries values
        {"kind": "apply", "code": {"nested": "document"}},
        {"kind": "apply", "code": ["a"]},
        {"kind": "apply", "generation_after": 1.5},
        {"kind": "apply", "problems": [{"code": "X", "pointer": "/a", "message": "value 42"}]},
        {"kind": "apply", "problems": [{"code": {"deep": 1}}]},
        {"kind": "apply", "problems": "not a list"},
        {"kind": "apply", "problems": [{"code": "X"}] * 101},
    ],
)
def test_append_refuses_anything_outside_the_record_fields(tmp_path: Path, record: dict) -> None:
    log = AuditLog(tmp_path)
    with pytest.raises(ValueError):
        log.append(record)
    assert not (tmp_path / "audit.jsonl").exists()
    log.append({"kind": "apply", "phase": "finished", "state": "active"})
    assert next(log.records())["seq"] == 1 and log.verify()


def test_append_accepts_every_record_field(tmp_path: Path) -> None:
    log = AuditLog(tmp_path)
    record = {
        "kind": "rollback", "phase": "finished", "state": "rejected", "code": "CONFIG_INVALID",
        "operation_id": "0b8a1f0e-3c1d-4f5e-9a7b-2c3d4e5f6a7b", "user": "admin", "draft_version": 3,
        "history_id": "1765600000000-0123456789ab", "sha_before": "a" * 64, "sha_after": "b" * 64,
        "generation_before": 4, "generation_after": None, "file_reverted": True, "durable": False,
        "problems": [{"code": "TLS_UNAVAILABLE", "pointer": "/spec/listeners/0/tls"}], "problem_count": 1,
        "http_status": 200, "duration_ms": 1234, "acknowledge_restart": False,
    }
    assert set(record) == RECORD_FIELDS
    assert {k: v for k, v in log.append(record).items() if k in record} == record


def test_audit_problems_caps_truncates_and_drops_messages() -> None:
    problems = [{"code": 7, "pointer": "/p/" + "x" * 300, "message": "value 10.0.0.1"} for _ in range(120)]
    stored = audit_problems([*problems, "not a dict"])
    assert stored["problem_count"] == 120 and len(stored["problems"]) == 50
    assert stored["problems"][0] == {"code": "7", "pointer": ("/p/" + "x" * 300)[:256]}
    assert audit_problems(None) == {"problems": [], "problem_count": 0}


def test_find_outcome_finds_an_adopt_but_never_a_refusal(tmp_path: Path) -> None:
    log = AuditLog(tmp_path)
    log.append({"kind": "adopt_base", "phase": "single", "operation_id": "ad-1", "sha_after": "a" * 64})
    log.append({"kind": "apply_refused", "phase": "single", "operation_id": "op-1", "code": "live_config_drift"})
    log.append({"kind": "apply", "phase": "started", "operation_id": "op-2"})
    assert log.find_outcome("ad-1")["kind"] == "adopt_base"
    assert log.find_outcome("op-1") is None  # a refused request is evaluated again, never replayed
    assert log.find_outcome("op-2") is None  # still running (or dangling until reconciled)


def test_find_outcome_skips_a_write_time_refusal_but_finds_the_retry(tmp_path: Path) -> None:
    """Task 5 review I1 / Task 4 M5: a `finished` record with state `refused` closes the pair, never an outcome."""
    log = AuditLog(tmp_path)
    log.append({"kind": "apply", "phase": "started", "operation_id": "op-1"})
    log.append({"kind": "apply", "phase": "finished", "state": "refused", "code": "file_write_failed",
                "operation_id": "op-1", "http_status": 500})
    assert log.find_outcome("op-1") is None
    log.append({"kind": "apply", "phase": "started", "operation_id": "op-1"})
    log.append({"kind": "apply", "phase": "finished", "state": "active", "operation_id": "op-1", "http_status": 200})
    assert log.find_outcome("op-1")["state"] == "active"
