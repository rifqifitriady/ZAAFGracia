from __future__ import annotations

import asyncio
import json
import secrets
import ssl
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import pytest
from fake_kube import FakeKube
from tls_material import make_ca, server_context

from gateway_controller.kube import (
    GATEWAY_CLASSES,
    GATEWAYS,
    LEASES,
    PODS,
    ApiError,
    ApiUnavailable,
    Conflict,
    Forbidden,
    MAX_EVENT_BYTES,
    WATCH_POOL_MARGIN,
    Gone,
    KubeClient,
    NotFound,
    TokenSource,
    WatchEvent,
    in_cluster_url,
)

GW = "/apis/gateway.networking.k8s.io/v1/gateways"
GC = "/apis/gateway.networking.k8s.io/v1/gatewayclasses"
PODS_C = "/api/v1/pods"
TOKEN = secrets.token_urlsafe(32)  # generated per run: never a value that could be mistaken for a credential


def gateway(name: str, namespace: str = "ns", **spec: Any) -> dict[str, Any]:
    return {"apiVersion": "gateway.networking.k8s.io/v1", "kind": "Gateway", "metadata": {"name": name, "namespace": namespace}, "spec": spec}


def run(scenario: Callable[[FakeKube, KubeClient], Coroutine[Any, Any, None]], tmp_path: Path) -> None:
    async def main() -> None:
        fake = FakeKube()
        await fake.start()
        token = tmp_path / "token"
        token.write_text(TOKEN + "\n")
        client = KubeClient(fake.url, TokenSource(token))
        try:
            await scenario(fake, client)
        finally:
            await client.aclose()
            await fake.stop()

    asyncio.run(main())


def test_list_paginates_with_continue_and_returns_the_list_resource_version(tmp_path: Path) -> None:
    async def scenario(fake: FakeKube, client: KubeClient) -> None:
        for index in range(5):
            fake.apply(GW, gateway(f"g{index}"))
        pages, token = [], None
        while True:
            page = await client.list(GATEWAYS.at("ns"), limit=2, continue_token=token)
            pages.append([i["metadata"]["name"] for i in page.items])
            assert page.resource_version == str(fake.rv)
            token = page.continue_token
            if token is None:
                break
        assert pages == [["g0", "g1"], ["g2", "g3"], ["g4"]]
        assert all(r.query.get("limit") == "2" for r in fake.seen("GET"))

    run(scenario, tmp_path)


def test_a_namespaced_list_sees_only_its_namespace_and_a_label_selector_filters(tmp_path: Path) -> None:
    async def scenario(fake: FakeKube, client: KubeClient) -> None:
        fake.apply(GW, gateway("a", "one"))
        fake.apply(GW, gateway("b", "two"))
        for name, app in (("p1", "dp"), ("p2", "other")):
            fake.apply(PODS_C, {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "namespace": "one", "labels": {"app": app}}, "spec": {"containers": []}})
        assert [i["metadata"]["name"] for i in (await client.list(GATEWAYS.at("one"))).items] == ["a"]
        assert [i["metadata"]["name"] for i in (await client.list(PODS.at("one"), label_selector="app=dp")).items] == ["p1"]
        partial = await client.list(PODS.at("one"), metadata_only=True)
        assert "spec" not in partial.items[0]
        assert "PartialObjectMetadataList" in fake.requests[-1].accept

    run(scenario, tmp_path)


def test_the_bearer_token_is_sent_and_reread_after_a_minute(tmp_path: Path) -> None:
    async def main() -> None:
        fake = FakeKube()
        await fake.start()
        token = tmp_path / "token"
        token.write_text("first")
        now = [0.0]
        client = KubeClient(fake.url, TokenSource(token, clock=lambda: now[0]))
        try:
            await client.list(GATEWAY_CLASSES)
            token.write_text("second")
            now[0] = 59.0
            await client.list(GATEWAY_CLASSES)
            now[0] = 61.0
            await client.list(GATEWAY_CLASSES)
            assert [r.authorization for r in fake.requests] == ["Bearer first", "Bearer first", "Bearer second"]
        finally:
            await client.aclose()
            await fake.stop()

    asyncio.run(main())


def test_get_update_and_merge_patch_use_the_resource_version_as_a_precondition(tmp_path: Path) -> None:
    async def scenario(fake: FakeKube, client: KubeClient) -> None:
        lease = {"apiVersion": "coordination.k8s.io/v1", "kind": "Lease", "metadata": {"name": "l", "namespace": "ns"}, "spec": {"holderIdentity": "a"}}
        fake.apply("/apis/coordination.k8s.io/v1/leases", lease)
        resource = LEASES.at("ns")
        current = await client.get(resource, "l")
        current["spec"]["holderIdentity"] = "b"
        written = await client.update(resource, "l", current)
        assert written["spec"]["holderIdentity"] == "b"
        assert written["metadata"]["resourceVersion"] != current["metadata"]["resourceVersion"]
        with pytest.raises(Conflict):  # the stale copy loses
            await client.update(resource, "l", current)
        patched = await client.merge_patch(resource, "l", {"metadata": {"annotations": {"x": "1"}, "resourceVersion": written["metadata"]["resourceVersion"]}})
        assert patched["metadata"]["annotations"] == {"x": "1"}
        with pytest.raises(Conflict):
            await client.merge_patch(resource, "l", {"metadata": {"resourceVersion": written["metadata"]["resourceVersion"], "annotations": {"y": "2"}}})
        with pytest.raises(ValueError, match="resourceVersion"):
            await client.update(resource, "l", {"metadata": {"name": "l"}})
        with pytest.raises(NotFound):
            await client.get(resource, "absent")
        assert {r.method for r in fake.requests} <= {"GET", "PUT", "PATCH"}  # never POST or DELETE

    run(scenario, tmp_path)


def test_patch_status_writes_only_status(tmp_path: Path) -> None:
    async def scenario(fake: FakeKube, client: KubeClient) -> None:
        fake.apply(GW, gateway("g", port=80))
        result = await client.patch_status(GATEWAYS.at("ns"), "g", {"status": {"conditions": [{"type": "Accepted"}]}, "spec": {"port": 1}})
        assert result["status"]["conditions"][0]["type"] == "Accepted"
        assert result["spec"] == {"port": 80}
        assert fake.requests[-1].path.endswith("/gateways/g/status")

    run(scenario, tmp_path)


def test_error_statuses_become_typed_errors_without_the_server_message(tmp_path: Path) -> None:
    async def scenario(fake: FakeKube, client: KubeClient) -> None:
        fake.fail("GET", GC, 403, "Forbidden")
        with pytest.raises(Forbidden) as caught:
            await client.list(GATEWAY_CLASSES)
        assert (caught.value.status, caught.value.reason) == (403, "Forbidden")
        assert "SENTINEL" not in str(caught.value)
        fake.fail("GET", GC, 500, "Internal-Error 42!")
        with pytest.raises(ApiError) as other:
            await client.list(GATEWAY_CLASSES)
        assert (type(other.value), other.value.status, other.value.reason) == (ApiError, 500, "InternalError")
        fake.uninstall("gatewayclasses")
        with pytest.raises(NotFound):
            await client.list(GATEWAY_CLASSES)

    run(scenario, tmp_path)


def test_an_unreachable_server_is_api_unavailable(tmp_path: Path) -> None:
    async def main() -> None:
        token = tmp_path / "token"
        token.write_text("t")
        client = KubeClient("http://127.0.0.1:1", TokenSource(token))
        try:
            with pytest.raises(ApiUnavailable) as caught:
                await client.list(GATEWAY_CLASSES)
            assert caught.value.reason == "connect"
        finally:
            await client.aclose()

    asyncio.run(main())


async def collect(client: KubeClient, resource_version: str, **kwargs: Any) -> list[WatchEvent]:
    return [e async for e in client.watch(GATEWAYS.at("ns"), resource_version=resource_version, timeout_seconds=55, **kwargs)]


def test_a_watch_replays_history_streams_new_events_and_ends_with_a_bookmark(tmp_path: Path) -> None:
    async def scenario(fake: FakeKube, client: KubeClient) -> None:
        fake.watch_cap = 0.3
        start = str(fake.rv)
        fake.apply(GW, gateway("a"))
        task = asyncio.create_task(collect(client, start))
        await asyncio.sleep(0.1)
        fake.apply(GW, gateway("a", port=2))
        fake.remove(GW, "ns", "a")
        events = await asyncio.wait_for(task, 3)
        assert [e.type for e in events] == ["ADDED", "MODIFIED", "DELETED", "BOOKMARK"]
        assert events[-1].object["metadata"]["resourceVersion"] == str(fake.rv)
        query = fake.requests[-1].query
        assert (query["watch"], query["allowWatchBookmarks"], query["timeoutSeconds"], query["resourceVersion"]) == ("true", "true", "55", start)

    run(scenario, tmp_path)


def test_a_bookmark_never_skips_events_that_were_still_waiting_to_be_sent(tmp_path: Path) -> None:
    async def scenario(fake: FakeKube, client: KubeClient) -> None:
        fake.watch_cap = 0.2
        fake.stall = True  # the server is slow to send: the event is queued, and the watch deadline passes before it goes out
        start = str(fake.rv)
        task = asyncio.create_task(collect(client, start))
        await asyncio.sleep(0.1)
        fake.apply(GW, gateway("a"))
        fake.remove(GW, "ns", "a")
        await asyncio.sleep(0.3)
        fake.stall = False
        events = await asyncio.wait_for(task, 3)
        assert [e.type for e in events] == ["ADDED", "DELETED", "BOOKMARK"]  # the bookmark at the end must not carry the client past them
        assert events[-1].object["metadata"]["resourceVersion"] == str(fake.rv)

    run(scenario, tmp_path)


def test_a_watch_too_old_is_gone_as_an_error_event_and_as_an_http_status(tmp_path: Path) -> None:
    async def scenario(fake: FakeKube, client: KubeClient) -> None:
        old = str(fake.rv)
        fake.apply(GW, gateway("a"))
        fake.compact(GW)
        with pytest.raises(Gone) as caught:
            await collect(client, old)
        assert caught.value.reason == "Expired" and "SENTINEL" not in str(caught.value)
        fake.gone_as_http = True
        with pytest.raises(Gone):
            await collect(client, old)

    run(scenario, tmp_path)


def test_an_error_event_in_the_stream_raises_and_a_cut_connection_is_a_protocol_error(tmp_path: Path) -> None:
    async def scenario(fake: FakeKube, client: KubeClient) -> None:
        fake.watch_cap = 5
        task = asyncio.create_task(collect(client, str(fake.rv)))
        await asyncio.sleep(0.1)
        fake.inject_error_event(500, "InternalError")
        with pytest.raises(ApiError) as caught:
            await asyncio.wait_for(task, 3)
        assert caught.value.status == 500
        task = asyncio.create_task(collect(client, str(fake.rv)))
        await asyncio.sleep(0.1)
        fake.drop_watchers()
        with pytest.raises(ApiUnavailable) as cut:
            await asyncio.wait_for(task, 3)
        assert cut.value.reason == "protocol"

    run(scenario, tmp_path)


def test_a_silent_watch_ends_at_the_read_deadline_as_a_stall(tmp_path: Path) -> None:
    async def scenario(fake: FakeKube, client: KubeClient) -> None:
        fake.watch_cap = 5
        fake.stall = True
        with pytest.raises(ApiUnavailable) as caught:
            await asyncio.wait_for(collect(client, str(fake.rv), read_deadline=0.2), 3)
        assert caught.value.reason == "stall"

    run(scenario, tmp_path)


def test_a_metadata_only_watch_asks_for_and_gets_partial_objects(tmp_path: Path) -> None:
    async def scenario(fake: FakeKube, client: KubeClient) -> None:
        fake.watch_cap = 0.2
        start = str(fake.rv)
        fake.apply(PODS_C, {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "p", "namespace": "ns", "labels": {"a": "b"}}, "spec": {"containers": [{"env": "x"}]}})
        events = [e async for e in client.watch(PODS.at("ns"), resource_version=start, timeout_seconds=55, label_selector="a=b", metadata_only=True)]
        assert events[0].object["kind"] == "PartialObjectMetadata" and "spec" not in events[0].object
        assert "PartialObjectMetadata;" in fake.requests[-1].accept and fake.requests[-1].query["labelSelector"] == "a=b"

    run(scenario, tmp_path)


def test_group_discovery_tells_missing_from_other_versions(tmp_path: Path) -> None:
    async def scenario(fake: FakeKube, client: KubeClient) -> None:
        assert await client.group_versions("gateway.networking.k8s.io") is None
        fake.groups["gateway.networking.k8s.io"] = ["v1beta1"]
        assert await client.group_versions("gateway.networking.k8s.io") == ["v1beta1"]

    run(scenario, tmp_path)


def test_in_cluster_url_and_the_token_file_errors(tmp_path: Path) -> None:
    assert in_cluster_url({"KUBERNETES_SERVICE_HOST": "10.0.0.1", "KUBERNETES_SERVICE_PORT": "443"}) == "https://10.0.0.1:443"
    assert in_cluster_url({"KUBERNETES_SERVICE_HOST": "fd00::1", "KUBERNETES_SERVICE_PORT": "443"}) == "https://[fd00::1]:443"
    with pytest.raises(ValueError):
        in_cluster_url({})
    with pytest.raises(ApiUnavailable):
        TokenSource(tmp_path / "missing").get()


def test_the_wire_uses_the_documented_paths(tmp_path: Path) -> None:
    async def scenario(fake: FakeKube, client: KubeClient) -> None:
        await client.list(GATEWAY_CLASSES)
        await client.list(GATEWAYS.at("a"))
        await client.list(PODS.at("b"))
        assert [r.path for r in fake.requests] == [GC, f"{GW.replace('/gateways', '')}/namespaces/a/gateways", "/api/v1/namespaces/b/pods"]
        assert json.dumps(sorted({r.method for r in fake.requests})) == '["GET"]'

    run(scenario, tmp_path)


def test_tls_is_verified_against_the_configured_ca_and_another_ca_is_refused(tmp_path: Path) -> None:
    async def main() -> None:
        good, other = make_ca(tmp_path, "good"), make_ca(tmp_path, "other")
        fake = FakeKube()
        await fake.start(server_context(tmp_path, good))
        token = tmp_path / "token"
        token.write_text(TOKEN)
        trusting = KubeClient(fake.url, TokenSource(token), verify=ssl.create_default_context(cafile=str(good.cert)))
        stranger = KubeClient(fake.url, TokenSource(token), verify=ssl.create_default_context(cafile=str(other.cert)))
        try:
            assert (await trusting.list(GATEWAY_CLASSES)).items == []
            assert len(fake.requests) == 1
            with pytest.raises(ApiUnavailable) as caught:
                await stranger.list(GATEWAY_CLASSES)
            assert caught.value.reason == "connect"
            assert len(fake.requests) == 1  # the handshake failed, so no request and no token reached the server
            with pytest.raises(ValueError, match="cannot be switched off"):
                KubeClient(fake.url, TokenSource(token), verify=False)
        finally:
            await trusting.aclose()
            await stranger.aclose()
            await fake.stop()

    asyncio.run(main())


def test_the_proxy_environment_is_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:1")  # nothing listens there: a client that trusts the environment fails

    async def scenario(fake: FakeKube, client: KubeClient) -> None:
        assert (await client.list(GATEWAY_CLASSES)).items == []
        assert len(fake.requests) == 1

    run(scenario, tmp_path)


def test_a_redirect_is_never_followed_and_the_token_never_leaves(tmp_path: Path) -> None:
    async def scenario(fake: FakeKube, client: KubeClient) -> None:
        elsewhere = FakeKube()
        await elsewhere.start()
        fake.redirect_to = elsewhere.url
        try:
            with pytest.raises(ApiUnavailable) as listed:
                await client.list(GATEWAY_CLASSES)
            assert listed.value.reason == "bad_response"
            with pytest.raises(ApiUnavailable) as watched:  # a 307 is not an accepted watch either
                await collect(client, "1")
            assert watched.value.reason == "bad_response"
            with pytest.raises(ApiUnavailable):
                await client.get(LEASES.at("ns"), "l")
            assert elsewhere.requests == [] and elsewhere.token_seen == set()
            assert len(fake.requests) == 3
        finally:
            await elsewhere.stop()

    run(scenario, tmp_path)


def test_a_watch_line_that_never_ends_is_cut_off_while_it_is_read(tmp_path: Path) -> None:
    async def scenario(fake: FakeKube, client: KubeClient) -> None:
        fake.endless_line = True
        with pytest.raises(ApiUnavailable) as caught:
            await asyncio.wait_for(collect(client, "1"), 10)
        assert caught.value.reason == "event_too_large"
        assert MAX_EVENT_BYTES < fake.sent_endless < MAX_EVENT_BYTES + 4 * 1024 * 1024  # it stopped reading close to the cap

    run(scenario, tmp_path)


def test_a_list_page_over_the_byte_cap_is_refused_while_it_is_read(tmp_path: Path) -> None:
    async def scenario(fake: FakeKube, client: KubeClient) -> None:
        for index in range(3):
            fake.apply(GW, gateway(f"big{index}", annotations={"blob": f"{index}" + "x" * (3 * 1024 * 1024)}))
        with pytest.raises(ApiUnavailable) as caught:
            await client.list(GATEWAYS.at("ns"))
        assert caught.value.reason == "response_too_large"
        assert len((await client.list(GATEWAYS.at("ns"), limit=1)).items) == 1  # a smaller page fits

    run(scenario, tmp_path)


def test_the_token_never_appears_in_an_error_even_when_the_server_echoes_it(tmp_path: Path) -> None:
    async def scenario(fake: FakeKube, client: KubeClient) -> None:
        fake.message = f"unauthorized: Bearer {TOKEN}"
        fake.fail("GET", GC, 401, "Unauthorized", count=1)
        fake.fail("GET", "/apis/gateway.networking.k8s.io/v1/namespaces/ns/gateways", 401, "Unauthorized", count=1)
        with pytest.raises(ApiError) as caught:
            await client.list(GATEWAY_CLASSES)
        assert caught.value.status == 401
        assert TOKEN not in str(caught.value) and TOKEN not in repr(caught.value)
        with pytest.raises(ApiError) as watched:
            await collect(client, "1")
        assert TOKEN not in str(watched.value) and TOKEN not in repr(watched.value)

    run(scenario, tmp_path)


def test_a_watch_never_makes_a_lease_request_wait(tmp_path: Path) -> None:
    async def scenario(fake: FakeKube, client: KubeClient) -> None:
        fake.watch_cap = 30
        fake.apply("/apis/coordination.k8s.io/v1/leases", {"apiVersion": "coordination.k8s.io/v1", "kind": "Lease", "metadata": {"name": "l", "namespace": "ns"}, "spec": {}})
        watchers = [asyncio.create_task(collect(client, str(fake.rv))) for _ in range(2 + WATCH_POOL_MARGIN + 3)]  # more watches than the pool holds
        try:
            await asyncio.sleep(0.3)
            assert len(fake.watchers) == 2 + WATCH_POOL_MARGIN  # the rest wait in the list-and-watch pool
            lease = await asyncio.wait_for(client.get(LEASES.at("ns"), "l"), 2)
            assert await asyncio.wait_for(client.update(LEASES.at("ns"), "l", lease), 2)
        finally:
            for task in watchers:
                task.cancel()
            await asyncio.gather(*watchers, return_exceptions=True)

    async def main() -> None:
        fake = FakeKube()
        await fake.start()
        token = tmp_path / "token"
        token.write_text(TOKEN)
        client = KubeClient(fake.url, TokenSource(token), max_streams=2)
        try:
            await scenario(fake, client)
        finally:
            await client.aclose()
            await fake.stop()

    asyncio.run(main())
