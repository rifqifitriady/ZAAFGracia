"""The base configuration (read-only) and the versioned draft in STATE_DIR/draft.json."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from zaaf_console.files import read_json, write_json_private

DRAFT_FILE = "draft.json"
MAX_DOCUMENT_BYTES = 4 * 1024 * 1024


class BaseConfigError(Exception):
    """The --config file cannot be used as a base. The message is safe to print."""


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
    with path.open("rb") as handle:
        data = handle.read(MAX_DOCUMENT_BYTES + 1)
    if len(data) > MAX_DOCUMENT_BYTES:
        raise BaseConfigError(f"{path} is larger than {MAX_DOCUMENT_BYTES} bytes")
    try:
        document = json.loads(data)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BaseConfigError(f"{path} is not valid JSON") from error
    if not isinstance(document, dict):
        raise BaseConfigError(f"{path} must contain a JSON object")
    return document


class DraftStore:
    """Single-writer store. Every successful put increments the version, which is the ETag."""

    def __init__(self, path: Path, draft: Draft) -> None:
        self._path = path
        self._draft = draft

    @classmethod
    def open(cls, state_dir: Path, base: dict[str, Any]) -> DraftStore:
        """Loads STATE_DIR/draft.json, or starts version 1 from the base on first start."""
        path = state_dir / DRAFT_FILE
        if path.exists():
            record = read_json(path)
            return cls(path, Draft(int(record["version"]), record["document"]))
        store = cls(path, Draft(1, base))
        store._save()
        return store

    def get(self) -> Draft:
        return self._draft

    def put(self, document: dict[str, Any], if_match: int) -> Draft:
        if if_match != self._draft.version:
            raise VersionConflict(self._draft.version)
        self._draft = Draft(self._draft.version + 1, document)
        self._save()
        return self._draft

    def _save(self) -> None:
        write_json_private(self._path, {"version": self._draft.version, "document": self._draft.document})
