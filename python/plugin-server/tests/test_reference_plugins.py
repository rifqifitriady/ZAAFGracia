"""The plugins shipped under plugins/python, through the loader and a real server."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from gateway_plugin_server.loader import load_plugins
from gateway_plugin_server.proto.gateway.plugin.v1 import plugin_pb2 as pb

from helpers import execute_request, run, running

SHIPPED = Path(__file__).resolve().parents[3] / "plugins" / "python"


@pytest.fixture
def plugins(tmp_path: Path):
    """A copy with normal modes: a checkout made under umask 002 would be group-writable,
    which the loader (rightly) refuses."""
    target = tmp_path / "plugins"
    shutil.copytree(SHIPPED, target)
    for path in [target, *target.rglob("*")]:
        os.chmod(path, 0o755 if path.is_dir() else 0o644)
    return load_plugins(str(target))


def mutations(response: pb.ExecuteResponse) -> list[tuple[str, list[str]]]:
    return [(m.name, [v.decode() for v in m.values]) for m in response.continue_action.request_header_mutations]


def test_both_reference_plugins_load_and_are_described(plugins) -> None:
    assert sorted(plugins) == ["add-header", "tier"]

    async def scenario() -> None:
        async with running(plugins) as server:
            info = await server.stub.Describe(pb.DescribeRequest())
        assert [p.name for p in info.plugins] == ["add-header", "tier"]
        assert json.loads(info.plugins[0].config_schema_json)["required"] == ["value"]

    run(scenario())


def test_add_header_sets_x_gateway_from_its_config(plugins) -> None:
    async def scenario() -> None:
        async with running(plugins) as server:
            response = await server.stub.Execute(execute_request("add-header", plugin_config_json=b'{"value": "gateway-mvp"}'))
        assert mutations(response) == [("x-gateway", ["gateway-mvp"])]

    run(scenario())


def test_tier_maps_a_key_id_and_falls_back_to_the_default(plugins) -> None:
    config = b'{"default_tier": "free", "tiers": {"k-gold": "gold"}}'

    async def tier_for(*headers: pb.Header) -> list[tuple[str, list[str]]]:
        async with running(plugins) as server:
            return mutations(await server.stub.Execute(execute_request("tier", plugin_config_json=config, allowed_headers=list(headers))))

    assert run(tier_for(pb.Header(name="x-api-key-id", values=[b"k-gold"]))) == [("x-tier", ["gold"])]
    assert run(tier_for(pb.Header(name="x-api-key-id", values=[b"unknown"]))) == [("x-tier", ["free"])]
    assert run(tier_for()) == [("x-tier", ["free"])]


def test_tier_treats_an_unusable_mapped_value_as_no_tier(plugins) -> None:
    key = pb.Header(name="x-api-key-id", values=[b"k-odd"])

    async def tier_for(tiers: str) -> list[tuple[str, list[str]]]:
        config = ('{"default_tier": "free", "tiers": %s}' % tiers).encode()
        async with running(plugins) as server:
            return mutations(await server.stub.Execute(execute_request("tier", plugin_config_json=config, allowed_headers=[key])))

    assert run(tier_for('{"k-odd": null}')) == []
    assert run(tier_for('{"k-odd": ""}')) == []
    assert run(tier_for('{"k-odd": 5}')) == []
    assert run(tier_for('{"k-odd": "gold"}')) == [("x-tier", ["gold"])]


def test_tier_describes_its_config_schema(plugins) -> None:
    async def scenario() -> None:
        async with running(plugins) as server:
            info = await server.stub.Describe(pb.DescribeRequest())
        schema = json.loads(next(p for p in info.plugins if p.name == "tier").config_schema_json)
        assert schema["required"] == ["default_tier"]
        assert schema["additionalProperties"] is False
        assert sorted(schema["properties"]) == ["default_tier", "tiers"]

    run(scenario())
