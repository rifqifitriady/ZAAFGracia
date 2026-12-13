from __future__ import annotations

import json
import stat
import threading
from pathlib import Path

import pytest
from conftest import EXAMPLE_CONFIG

from zaaf_console import drafts
from zaaf_console.drafts import BaseConfigError, DraftFileError, DraftStore, VersionConflict, load_base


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


def test_load_base_wraps_a_missing_file_and_a_directory(tmp_path: Path) -> None:
    with pytest.raises(BaseConfigError, match="cannot be read"):
        load_base(tmp_path / "missing.json")
    with pytest.raises(BaseConfigError, match="cannot be read"):
        load_base(tmp_path)


def test_load_base_wraps_deeply_nested_json(tmp_path: Path) -> None:
    path = tmp_path / "config.json"
    path.write_bytes(b"[" * 1_000_000 + b"]" * 1_000_000)
    with pytest.raises(BaseConfigError, match="not valid JSON"):
        load_base(path)


@pytest.mark.parametrize("constant", [b"NaN", b"Infinity", b"-Infinity"])
def test_load_base_rejects_non_finite_numbers(tmp_path: Path, constant: bytes) -> None:
    path = tmp_path / "config.json"
    path.write_bytes(b'{"a": ' + constant + b"}")
    with pytest.raises(BaseConfigError, match="not valid JSON"):
        load_base(path)


def test_put_that_fails_to_write_changes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = DraftStore.open(tmp_path, {"a": 1})
    real_write = drafts.write_json_private
    calls = {"n": 0}

    def flaky(path: Path, value: object) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("disk full")
        real_write(path, value)

    monkeypatch.setattr(drafts, "write_json_private", flaky)
    with pytest.raises(OSError, match="disk full"):
        store.put({"a": 2}, if_match=1)
    assert store.get().version == 1
    assert store.get().document == {"a": 1}
    assert json.loads((tmp_path / "draft.json").read_text()) == {"version": 1, "document": {"a": 1}}
    assert store.put({"a": 2}, if_match=1).version == 2
    assert store.get().document == {"a": 2}


def test_concurrent_puts_with_the_same_if_match_have_one_winner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = DraftStore.open(tmp_path, {"a": 1})
    real_write = drafts.write_json_private

    def slow(path: Path, value: object) -> None:
        threading.Event().wait(0.05)  # widen the race window between check and assignment
        real_write(path, value)

    monkeypatch.setattr(drafts, "write_json_private", slow)
    barrier = threading.Barrier(2)
    outcomes: dict[str, object] = {}

    def worker(name: str) -> None:
        barrier.wait()
        try:
            outcomes[name] = store.put({"winner": name}, if_match=1)
        except VersionConflict as conflict:
            outcomes[name] = conflict

    threads = [threading.Thread(target=worker, args=(name,)) for name in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    winners = [n for n, o in outcomes.items() if isinstance(o, drafts.Draft)]
    losers = [o for o in outcomes.values() if isinstance(o, VersionConflict)]
    assert len(winners) == 1
    assert len(losers) == 1
    assert losers[0].current_version == 2
    assert store.get().version == 2
    assert store.get().document == {"winner": winners[0]}
    assert json.loads((tmp_path / "draft.json").read_text())["document"] == {"winner": winners[0]}


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b'{"version": 3, "docu', "not valid JSON"),
        (b"[1]", "must contain a JSON object"),
        (b'{"document": {}}', "no valid version"),
        (b'{"version": "3", "document": {}}', "no valid version"),
        (b'{"version": true, "document": {}}', "no valid version"),
        (b'{"version": 1.0, "document": {}}', "no valid version"),
        (b'{"version": 0, "document": {}}', "no valid version"),
        (b'{"version": 1}', "no valid document"),
        (b'{"version": 1, "document": [1]}', "no valid document"),
        (b'{"version": 1, "document": "secret-token"}', "no valid document"),
        (b'{"version": NaN, "document": {}}', "not valid JSON"),
        (b"\xff\xfe", "not valid JSON"),
    ],
)
def test_open_fails_closed_on_a_malformed_draft(tmp_path: Path, content: bytes, message: str) -> None:
    (tmp_path / "draft.json").write_bytes(content)
    with pytest.raises(DraftFileError, match=message) as error:
        DraftStore.open(tmp_path, {"a": 1})
    assert "secret-token" not in str(error.value)
    assert (tmp_path / "draft.json").read_bytes() == content  # nothing was overwritten


def test_open_wraps_an_unreadable_draft(tmp_path: Path) -> None:
    (tmp_path / "draft.json").mkdir()
    with pytest.raises(DraftFileError, match="cannot be read"):
        DraftStore.open(tmp_path, {"a": 1})
