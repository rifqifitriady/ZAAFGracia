"""The base configuration (read-only) and the versioned draft in STATE_DIR/draft.json."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from zaaf_console.files import parse_json, write_json_private

DRAFT_FILE = "draft.json"
MAX_DOCUMENT_BYTES = 4 * 1024 * 1024


class BaseConfigError(Exception):
    """The --config file cannot be used as a base. The message is safe to print."""


class DraftFileError(Exception):
    """STATE_DIR/draft.json exists but cannot be trusted. The message is safe to print."""


class VersionConflict(Exception):
    def __init__(self, current_version: int) -> None:
        super().__init__(f"the draft is at version {current_version}")
        self.current_version = current_version


@dataclass(frozen=True)
class Draft:
    version: int
    document: dict[str, Any]


def load_base(path: Path) -> dict[str, Any]:
    """Reads the --config file. It must be a JSON object of at most 4 MiB. It is never written."""
    try:
        with path.open("rb") as handle:
            data = handle.read(MAX_DOCUMENT_BYTES + 1)
    except OSError as error:
        raise BaseConfigError(f"{path} cannot be read ({type(error).__name__})") from error
    if len(data) > MAX_DOCUMENT_BYTES:
        raise BaseConfigError(f"{path} is larger than {MAX_DOCUMENT_BYTES} bytes")
    try:
        document = parse_json(data)
    except (ValueError, RecursionError) as error:  # includes UnicodeDecodeError and JSONDecodeError
        raise BaseConfigError(f"{path} is not valid JSON") from error
    if not isinstance(document, dict):
        raise BaseConfigError(f"{path} must contain a JSON object")
    return document


def _read_draft(path: Path) -> Draft:
    """Reads and validates draft.json, failing closed. Messages never include file contents."""
    try:
        data = path.read_bytes()
    except OSError as error:
        raise DraftFileError(f"{path} cannot be read ({type(error).__name__})") from error
    try:
        record = parse_json(data)
    except (ValueError, RecursionError) as error:
        raise DraftFileError(f"{path} is not valid JSON") from error
    if not isinstance(record, dict):
        raise DraftFileError(f"{path} must contain a JSON object")
    version = record.get("version")
    if type(version) is not int or version < 1:
        raise DraftFileError(f"{path} has no valid version (an integer of at least 1 is required)")
    document = record.get("document")
    if not isinstance(document, dict):
        raise DraftFileError(f"{path} has no valid document (a JSON object is required)")
    return Draft(version, document)


class DraftStore:
    """Single-writer store. Every successful put increments the version, which is the ETag."""

    def __init__(self, path: Path, draft: Draft) -> None:
        self._path = path
        self._draft = draft
        self._lock = threading.Lock()

    @classmethod
    def open(cls, state_dir: Path, base: dict[str, Any]) -> DraftStore:
        """Loads STATE_DIR/draft.json, or starts version 1 from the base on first start.

        Raises DraftFileError when an existing draft.json is unreadable or malformed."""
        path = state_dir / DRAFT_FILE
        if path.exists():
            return cls(path, _read_draft(path))
        draft = Draft(1, base)
        _save(path, draft)
        return cls(path, draft)

    def get(self) -> Draft:
        with self._lock:
            return self._draft

    def put(self, document: dict[str, Any], if_match: int) -> Draft:
        """Replaces the document if if_match is the current version. The in-memory draft changes only
        after the write succeeded, and the check, write and assignment are one atomic step."""
        with self._lock:
            if if_match != self._draft.version:
                raise VersionConflict(self._draft.version)
            new = Draft(self._draft.version + 1, document)
            _save(self._path, new)
            self._draft = new
            return new


def _save(path: Path, draft: Draft) -> None:
    write_json_private(path, {"version": draft.version, "document": draft.document})
