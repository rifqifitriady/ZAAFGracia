from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest
from conftest import EXAMPLE_CONFIG

from zaaf_console.drafts import BaseConfigError, DraftStore, VersionConflict, load_base


def test_load_base_reads_the_example() -> None:
    assert load_base(EXAMPLE_CONFIG)["kind"] == "GatewayConfig"


@pytest.mark.parametrize(
    ("content", "message"),
    [(b"{not json", "not valid JSON"), (b"[1, 2]", "must contain a JSON object"), (b"\xff\xfe", "not valid JSON")],
)
def test_load_base_rejects_unusable_files(tmp_path: Path, content: bytes, message: str) -> None:
    path = tmp_path / "config.json"
    path.write_bytes(content)
    with pytest.raises(BaseConfigError, match=message):
        load_base(path)


def test_load_base_rejects_files_over_4_mib(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_bytes(b'{"a": "' + b"x" * (4 * 1024 * 1024) + b'"}')
    with pytest.raises(BaseConfigError, match="larger than 4194304 bytes"):
        load_base(path)


def test_first_open_starts_version_1_from_the_base(tmp_path: Path) -> None:
    store = DraftStore.open(tmp_path, {"a": 1})
    assert store.get().version == 1
    assert store.get().document == {"a": 1}
    assert stat.S_IMODE((tmp_path / "draft.json").stat().st_mode) == 0o600


def test_put_with_current_version_increments_and_persists(tmp_path: Path) -> None:
    store = DraftStore.open(tmp_path, {"a": 1})
    draft = store.put({"a": 2}, if_match=1)
    assert draft.version == 2
    reopened = DraftStore.open(tmp_path, {"a": 1})
    assert reopened.get().version == 2
    assert reopened.get().document == {"a": 2}
    assert json.loads((tmp_path / "draft.json").read_text())["version"] == 2


def test_put_with_stale_version_is_refused(tmp_path: Path) -> None:
    store = DraftStore.open(tmp_path, {"a": 1})
    store.put({"a": 2}, if_match=1)
    with pytest.raises(VersionConflict) as conflict:
        store.put({"a": 3}, if_match=1)
    assert conflict.value.current_version == 2
    assert store.get().document == {"a": 2}


def test_base_file_is_never_written(tmp_path: Path) -> None:
    base_path = tmp_path / "base.json"
    base_path.write_text(EXAMPLE_CONFIG.read_text())
    before = base_path.read_bytes()
    state = tmp_path / "state"
    state.mkdir()
    store = DraftStore.open(state, load_base(base_path))
    store.put({"changed": True}, if_match=1)
    assert base_path.read_bytes() == before
