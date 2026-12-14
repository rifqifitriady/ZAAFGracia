"""Append-only audit log of applies (STATE_DIR/audit.jsonl), 10 MiB x 5 files, each line hash-chained.

The chain detects edits and deletions inside the kept files; it is not a security boundary (whoever can
write the state dir can rewrite the chain). Records never hold config bodies, passwords, session ids or
messages that carry values: `append` accepts only the fields in `RECORD_FIELDS`, with short scalar values.

One `AuditLog` per state dir. Across processes this rests on `apply.lock`, which the `Applier` holds with
`flock` for the process lifetime (a second console on the same state dir exits with `state_dir_in_use`);
the app creates the one instance next to its `Applier`. `append` also re-reads the chain head whenever
the file changed under it, so a stray second instance cannot fork the chain.

Readers (`records`, `verify`, `query`, `find_outcome`) copy the kept files under the same lock as
`append` and parse outside it, so a concurrent append or rotation (FastAPI runs sync routes in a thread
pool) never shows them a half-written line or a file twice.

A damaged line never takes the console down (U3a final review I1). `append` writes the whole line or
cuts the file back to its old size and raises. A partial last line left by a crash is dropped when the log
is opened (or kept, when only its newline was lost). The readers skip any line that is not a record and
log it once; `verify()` is the integrity check and fails on it, `damaged_lines()` counts them.
"""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

_log = logging.getLogger(__name__)

AUDIT_FILE = "audit.jsonl"
MAX_FILE_BYTES = 10 * 1024 * 1024
KEEP_FILES = 5  # audit.jsonl plus audit.jsonl.1 .. .4
GENESIS = "0" * 64
# The state of a `finished` record that closes a refusal: nothing was written and the outcome is not stored.
REFUSED = "refused"

# The only keys a caller may write; `seq`, `ts_ms`, `prev_hash` and `hash` are added by `append`.
RECORD_FIELDS = frozenset({
    "kind", "phase", "state", "code", "operation_id", "user", "draft_version", "history_id",
    "sha_before", "sha_after", "generation_before", "generation_after", "file_reverted", "durable",
    "problems", "problem_count", "http_status", "duration_ms", "acknowledge_restart",
})
PROBLEM_FIELDS = frozenset({"code", "pointer"})
MAX_TEXT = 256  # identifiers, codes, shas and JSON pointers; anything longer is likely a value
MAX_PROBLEMS = 100
PROBLEMS_KEPT = 50  # what callers store of a long problem list, plus `problem_count`


def audit_problems(problems: Any) -> dict[str, Any]:
    """`problems` (first PROBLEMS_KEPT, code and pointer only, truncated) and `problem_count` for a record.

    Messages are dropped: they can quote configuration values. Anything that is not a dict is skipped."""
    items = [p for p in problems if isinstance(p, dict)] if isinstance(problems, list) else []
    kept = [
        {"code": str(p.get("code", ""))[:MAX_TEXT], "pointer": str(p.get("pointer", ""))[:MAX_TEXT]}
        for p in items[:PROBLEMS_KEPT]
    ]
    return {"problems": kept, "problem_count": len(items)}


def _scalar_ok(value: Any) -> bool:
    if value is None or isinstance(value, bool) or type(value) is int:
        return True
    return isinstance(value, str) and len(value) <= MAX_TEXT


def _check_record(record: dict[str, Any]) -> None:
    """Raises ValueError for any key outside RECORD_FIELDS or any value that could carry a body or secret."""
    for key, value in record.items():
        if key not in RECORD_FIELDS:
            raise ValueError(f"audit records cannot hold the field {key!r}")
        if key == "problems":
            if not isinstance(value, list) or len(value) > MAX_PROBLEMS:
                raise ValueError("audit problems must be a short list")
            for problem in value:
                if not isinstance(problem, dict) or not set(problem) <= PROBLEM_FIELDS:
                    raise ValueError("audit problems hold only code and pointer")
                if not all(isinstance(v, str) and len(v) <= MAX_TEXT for v in problem.values()):
                    raise ValueError("audit problem fields must be short strings")
        elif not _scalar_ok(value):
            raise ValueError(f"audit field {key!r} must be a short scalar")


def _canonical(record: dict[str, Any]) -> bytes:
    return json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def _line_hash(record_without_hash: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical(record_without_hash)).hexdigest()


def _parse(line: bytes) -> dict[str, Any] | None:
    """The record on one line, or None when the line is not one (torn, glued or edited)."""
    try:
        record = json.loads(line)
    except ValueError:  # JSONDecodeError and UnicodeDecodeError
        return None
    if not isinstance(record, dict) or type(record.get("seq")) is not int or not isinstance(record.get("hash"), str):
        return None
    return record


def _is_outcome(record: dict[str, Any]) -> bool:
    """The record that closes an operation (see `find_outcome`)."""
    phase = record.get("phase")
    if phase == "finished":
        return record.get("state") != REFUSED
    return phase == "single" and record.get("kind") == "adopt_base"


def _write_all(fd: int, data: bytes) -> None:
    """`os.write` until every byte is written: a regular file can take only part of the buffer (near ENOSPC)."""
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError(errno.ENOSPC, "The audit log could not be written.")
        view = view[written:]


class AuditLog:
    def __init__(
        self,
        state_dir: Path,
        *,
        max_bytes: int = MAX_FILE_BYTES,
        keep: int = KEEP_FILES,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._path = state_dir / AUDIT_FILE
        self._max_bytes = max_bytes
        self._keep = keep
        self._clock = clock
        self._lock = threading.Lock()
        self._damage_logged = False
        # The operation ids that have an outcome, and the head they were read at (None: not built yet). A new
        # id (every new POST) is answered from it instead of a scan of up to 50 MiB.
        self._outcome_ids: set[Any] | None = None
        self._indexed_head: tuple[int, int] | None = None
        self._repair_tail()
        self._last_hash, self._next_seq = self._tail()
        self._head = self._identity()

    def _identity(self) -> tuple[int, int] | None:
        """(inode, size) of the newest file: changes on every append and rotation by anyone."""
        try:
            info = self._path.stat()
        except FileNotFoundError:
            return None
        return info.st_ino, info.st_size

    def _files_oldest_first(self) -> list[Path]:
        rotated = [self._path.with_name(f"{AUDIT_FILE}.{i}") for i in range(self._keep - 1, 0, -1)]
        return [p for p in [*rotated, self._path] if p.exists()]

    def _repair_tail(self) -> None:
        """A crash during `append` can leave a partial last line. It never completed (`append` did not return),
        so it is dropped; a whole record that lost only its newline is kept and given one."""
        try:
            fd = os.open(self._path, os.O_RDWR | os.O_NOFOLLOW)
        except FileNotFoundError:
            return
        try:
            data = _read_fd(fd)
            if not data or data.endswith(b"\n"):
                return
            start = data.rfind(b"\n") + 1
            if _parse(data[start:]) is not None:
                _write_all(fd, b"\n")
                _log.warning("The last audit line had lost its newline; it was completed.")
            else:
                os.ftruncate(fd, start)
                _log.warning("The last audit line was incomplete (an interrupted write); it was dropped.")
            os.fsync(fd)
        finally:
            os.close(fd)

    def _tail(self) -> tuple[str, int]:
        """(hash, next seq) of the newest record; lines that are not records are passed over."""
        for path in reversed(self._files_oldest_first()):
            for line in reversed(path.read_bytes().splitlines()):
                record = _parse(line)
                if record is not None:
                    return record["hash"], record["seq"] + 1
                self._note_damage()
        return GENESIS, 1

    def _note_damage(self) -> None:
        if not self._damage_logged:
            self._damage_logged = True
            _log.warning("The audit log has a damaged line; it is skipped. verify() reports it.")

    def append(self, record: dict[str, Any]) -> dict[str, Any]:
        """Adds `seq`, `ts_ms`, `prev_hash` and `hash`, appends one line and fsyncs it."""
        _check_record(record)
        with self._lock:
            if self._identity() != self._head:  # another writer moved the head: continue its chain, never fork it
                self._last_hash, self._next_seq = self._tail()
            entry = {**record, "seq": self._next_seq, "ts_ms": int(self._clock() * 1000), "prev_hash": self._last_hash}
            entry["hash"] = _line_hash(entry)
            line = _canonical(entry) + b"\n"
            if self._path.exists() and self._path.stat().st_size + len(line) > self._max_bytes:
                self._rotate()
            fd = os.open(self._path, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            try:
                before = os.fstat(fd)
                if before.st_size and os.pread(fd, 1, before.st_size - 1) != b"\n":
                    line = b"\n" + line  # a torn line someone else left: never glue this record onto it
                try:
                    _write_all(fd, line)
                    os.fsync(fd)
                except BaseException:
                    _cut_back(fd, before.st_size)
                    raise
                info = os.fstat(fd)
            finally:
                os.close(fd)
            if self._outcome_ids is not None and self._indexed_head == (before.st_ino, before.st_size):
                if _is_outcome(entry):
                    self._outcome_ids.add(entry.get("operation_id"))
                self._indexed_head = (info.st_ino, info.st_size)
            self._head = (info.st_ino, info.st_size)
            self._last_hash = entry["hash"]
            self._next_seq += 1
            return entry

    def _rotate(self) -> None:
        oldest = self._path.with_name(f"{AUDIT_FILE}.{self._keep - 1}")
        oldest.unlink(missing_ok=True)
        for i in range(self._keep - 2, 0, -1):
            source = self._path.with_name(f"{AUDIT_FILE}.{i}")
            if source.exists():
                os.replace(source, self._path.with_name(f"{AUDIT_FILE}.{i + 1}"))
        os.replace(self._path, self._path.with_name(f"{AUDIT_FILE}.1"))
        self._outcome_ids = None  # outcomes rotated away are no longer found

    def _snapshot(self) -> list[bytes]:
        """The kept files' bytes, oldest first, read under the append lock (no rotation or half line in between)."""
        with self._lock:
            return [path.read_bytes() for path in self._files_oldest_first()]

    def records(self) -> Iterator[dict[str, Any]]:
        """Every kept record, newest first (a snapshot taken at the first `next`). Damaged lines are skipped."""
        for data in reversed(self._snapshot()):
            for line in reversed(data.splitlines()):
                record = _parse(line)
                if record is None:
                    self._note_damage()
                    continue
                yield record

    def damaged_lines(self) -> int:
        """How many kept lines are not records (torn, glued or edited); the readers skip them."""
        return sum(1 for data in self._snapshot() for line in data.splitlines() if _parse(line) is None)

    def verify(self) -> bool:
        """True when every kept line hashes correctly and links to the line before it.

        The first kept line may point at a rotated-away predecessor, so its prev_hash is not checked."""
        previous: str | None = None
        try:
            for data in self._snapshot():
                for line in data.splitlines():
                    entry = _parse(line)
                    if entry is None:
                        return False
                    claimed = entry.pop("hash", None)
                    if claimed != _line_hash(entry):
                        return False
                    if previous is not None and entry["prev_hash"] != previous:
                        return False
                    previous = claimed
        except (ValueError, KeyError, TypeError, AttributeError):
            return False  # a garbled line is a failed verification, not a crash
        return True

    def query(
        self, *, kind: str | None = None, state: str | None = None, limit: int = 50, before: int | None = None
    ) -> list[dict[str, Any]]:
        """Outcome records (no `started` halves), newest first, filtered and paged by `seq`."""
        limit = max(1, min(limit, 200))
        found: list[dict[str, Any]] = []
        for record in self.records():
            if record.get("phase") == "started":
                continue
            if before is not None and record["seq"] >= before:
                continue
            if kind is not None and record.get("kind") != kind:
                continue
            if state is not None and record.get("state") != state:
                continue
            found.append(record)
            if len(found) == limit:
                break
        return found

    def find_outcome(self, operation_id: str) -> dict[str, Any] | None:
        """The record that closed `operation_id`: an apply/rollback `finished` record or an adopt's `single`
        record. Refusals are never outcomes (a refused request runs again, U3-api-contract §1): `apply_refused`,
        `reauth_failed`, and a `finished` record with state `refused` (refused at write time, nothing written).

        An id without an outcome is answered from an index of the ids that have one, built once and kept up to
        date by `append`; it is rebuilt after a rotation or when another writer moved the head."""
        if operation_id not in self._outcome_index():
            return None
        for record in self.records():
            if record.get("operation_id") == operation_id and _is_outcome(record):
                return record
        return None

    def _outcome_index(self) -> set[Any]:
        with self._lock:
            head = self._identity()
            if self._outcome_ids is not None and self._indexed_head == head:
                return self._outcome_ids
            files = [path.read_bytes() for path in self._files_oldest_first()]
        ids = {
            record.get("operation_id")
            for data in files for line in data.splitlines()
            if (record := _parse(line)) is not None and _is_outcome(record)
        }
        with self._lock:
            if self._identity() == head:  # nothing was appended meanwhile: keep it
                self._outcome_ids, self._indexed_head = ids, head
        return ids


def _read_fd(fd: int) -> bytes:
    chunks: list[bytes] = []
    while chunk := os.read(fd, 1 << 20):
        chunks.append(chunk)
    return b"".join(chunks)


def _cut_back(fd: int, size: int) -> None:
    """Removes the bytes of a line that could not be written whole, so no partial record stays behind."""
    try:
        os.ftruncate(fd, size)
        os.fsync(fd)
    except OSError:
        _log.exception("A partial audit line could not be removed; readers skip it.")
