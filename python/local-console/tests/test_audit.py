from __future__ import annotations

import stat
from pathlib import Path

from zaaf_console.audit import AuditLog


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
