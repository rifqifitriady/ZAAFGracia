"""`gateway-controller fence` and `gateway-controller takeover` against the fake API server (K1 design 7.4 and 8.3)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from fake_kube import FakeKube
from test_failure_modes import CLASSES, MINE, NS, raw_class
from test_ledger import CONFIG_MAPS, NAME as LEDGER_NAME

from gateway_controller.main import EXIT_FAILED, EXIT_OK, EXIT_USAGE, main
from gateway_controller.ownership import set_id_for
from gateway_controller.trim import INSTALLATION_ANNOTATION

SET = set_id_for("test-eu1", NS, "public")


def write_config(path: Path, fake: FakeKube, token: Path, *, sets: list[dict[str, Any]] | None = None) -> Path:
    token.write_text("t")
    gateway = {"namespace": NS, "name": "public"}
    entries = sets if sets is not None else [{"gateway": gateway, "data_plane": {"namespace": NS, "statefulset": "public-dp", "pod_labels": {"app": "public-dp"}}, "listeners": [{"gateway_listener": "http", "address": "0.0.0.0:8080"}]}]
    document = {
        "cluster_id": "test-eu1", "namespace": NS, "watch_namespaces": [NS], "health": {"address": "127.0.0.1:0"},
        "kube": {"api_server": fake.url, "token_file": str(token), "ca_file": None},
        "sets": entries,
        "distributor": {"listen": {"address": "127.0.0.1:0"}, "certificate_file": str(token), "private_key_file": str(token), "client_ca_file": str(token)},
    }  # fmt: skip
    path.write_text(json.dumps(document))
    return path


async def fixture() -> FakeKube:
    fake = FakeKube()
    await fake.start()
    fake.apply(CONFIG_MAPS, {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": LEDGER_NAME, "namespace": NS}, "data": {}})
    fake.apply(CLASSES, raw_class(claim="other-ns/other-lease"))
    return fake


def entry_of(fake: FakeKube) -> dict[str, Any]:
    return json.loads(fake.get_object(CONFIG_MAPS, NS, LEDGER_NAME)["data"][str(SET)])


def test_fence_writes_the_epoch_and_refuses_a_lower_one(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    async def scenario() -> None:
        fake = await fixture()
        try:
            config = str(write_config(tmp_path / "c.json", fake, tmp_path / "token"))
            assert await asyncio.to_thread(main, ["fence", "--config", config, "--set", "public", "--epoch", "4000000000"]) == EXIT_OK
            assert "at epoch 4000000000" in capsys.readouterr().out
            written = entry_of(fake)
            assert (written["epoch"], written["generation"], written["content_sha256"]) == (4000000000, 1, "")
            assert written["installation"] == MINE and written["gateway"]["name"] == "public"
            assert await asyncio.to_thread(main, ["fence", "--config", config, "--set", f"{NS}/public", "--epoch", "3999999999"]) == EXIT_USAGE
            assert "above the current one" in capsys.readouterr().err
            assert entry_of(fake)["epoch"] == 4000000000  # unchanged
        finally:
            await fake.stop()

    asyncio.run(scenario())


def test_fence_refuses_an_epoch_above_what_a_node_takes_and_accepts_the_highest_one(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    async def scenario() -> None:
        fake = await fixture()
        try:
            config = str(write_config(tmp_path / "c.json", fake, tmp_path / "token"))
            assert await asyncio.to_thread(main, ["fence", "--config", config, "--set", "public", "--epoch", str(2**63)]) == EXIT_USAGE
            assert "--epoch: must be between 1 and 9223372036854775807" in capsys.readouterr().err
            assert not fake.get_object(CONFIG_MAPS, NS, LEDGER_NAME).get("data"), "nothing was written"
            assert await asyncio.to_thread(main, ["fence", "--config", config, "--set", "public", "--epoch", str(2**63 - 1)]) == EXIT_OK
            assert entry_of(fake)["epoch"] == 2**63 - 1
        finally:
            await fake.stop()

    asyncio.run(scenario())


def test_fence_names_a_set_that_does_not_exist_or_is_ambiguous(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    async def scenario() -> None:
        fake = await fixture()
        try:
            config = str(write_config(tmp_path / "c.json", fake, tmp_path / "token"))
            assert await asyncio.to_thread(main, ["fence", "--config", config, "--set", "missing", "--epoch", "5"]) == EXIT_USAGE
            assert "no set maps the Gateway 'missing'" in capsys.readouterr().err
            assert await asyncio.to_thread(main, ["fence", "--config", config, "--set", "public", "--epoch", "0"]) == EXIT_USAGE
            assert "--epoch: must be between 1 and 9223372036854775807" in capsys.readouterr().err
            second = {
                "gateway": {"namespace": "team-a", "name": "public"}, "data_plane": {"namespace": "team-a", "statefulset": "public-dp-b", "pod_labels": {"app": "b"}},
                "listeners": [{"gateway_listener": "http", "address": "0.0.0.0:8081"}],
            }  # fmt: skip
            first = {"gateway": {"namespace": NS, "name": "public"}, "data_plane": {"namespace": NS, "statefulset": "public-dp", "pod_labels": {"app": "public-dp"}}, "listeners": [{"gateway_listener": "http", "address": "0.0.0.0:8080"}]}
            both = str(write_config(tmp_path / "both.json", fake, tmp_path / "token", sets=[first, second]))
            assert await asyncio.to_thread(main, ["fence", "--config", both, "--set", "public", "--epoch", "5"]) == EXIT_USAGE
            assert "names more than one set" in capsys.readouterr().err
            assert not fake.get_object(CONFIG_MAPS, NS, LEDGER_NAME).get("data")  # nothing was written
        finally:
            await fake.stop()

    asyncio.run(scenario())


def test_takeover_replaces_the_claim_and_names_the_previous_holder(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    async def scenario() -> None:
        fake = await fixture()
        try:
            config = str(write_config(tmp_path / "c.json", fake, tmp_path / "token"))
            assert await asyncio.to_thread(main, ["takeover", "--config", config, "--class", "zaaf"]) == EXIT_OK
            assert "previous claim: other-ns/other-lease" in capsys.readouterr().out
            assert fake.get_object(CLASSES, "", "zaaf")["metadata"]["annotations"][INSTALLATION_ANNOTATION] == MINE
            assert await asyncio.to_thread(main, ["takeover", "--config", config, "--class", "missing"]) == EXIT_FAILED
            assert "does not exist" in capsys.readouterr().err
        finally:
            await fake.stop()

    asyncio.run(scenario())
