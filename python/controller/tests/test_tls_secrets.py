"""TLS Secrets: the shape check, the ids, the poll and the redaction (K1 design 10.6)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fake_kube import FakeKube
from tls_material import make_ca, server_pair

from gateway_controller.adapter import CERTIFICATE_INVALID, SECRET_FORBIDDEN, SecretRefs, secret_base
from gateway_controller.kube import LEASES, PODS, SECRET_POOL_SIZE, KubeClient, TokenSource
from gateway_controller.kube import SECRETS as KUBE_SECRETS
from gateway_controller.metrics import ControllerMetrics
from gateway_controller.settings import ConfigError, parse_settings
from gateway_controller.tls_secrets import MAX_BUNDLE_BYTES, MAX_PARALLEL_READS, MAX_VALUE_BYTES, HeldPin, Loaded, TlsSecrets, bundle_within_limit, oversized, parse, shape

SECRETS = "/api/v1/secrets"
CANARY = "CANARY-7f3a91c2d4e5"


@pytest.fixture(scope="module")
def pair(tmp_path_factory: pytest.TempPathFactory) -> tuple[bytes, bytes]:
    directory = tmp_path_factory.mktemp("pki")
    return server_pair(directory, make_ca(directory, "ca"))


def b64(value: bytes) -> str:
    return base64.b64encode(value).decode()


def secret(name: str, certificate: bytes, key: bytes, *, kind: str = "kubernetes.io/tls", namespace: str = "gateway-system", **extra: Any) -> dict[str, Any]:
    data = {"tls.crt": b64(certificate), "tls.key": b64(key), **extra}
    return {"apiVersion": "v1", "kind": "Secret", "type": kind, "metadata": {"name": name, "namespace": namespace}, "data": data}


def settings(*names: str, poll: int = 5) -> Any:
    return parse_settings(
        {
            "cluster_id": "test-eu1",
            "namespace": "gateway-system",
            "watch_namespaces": ["gateway-system"],
            "secrets": {"poll_seconds": poll},
            "sets": [
                {
                    "gateway": {"namespace": "gateway-system", "name": "public"},
                    "data_plane": {"namespace": "gateway-system", "statefulset": "public-dp", "pod_labels": {"app": "public-dp"}},
                    "listeners": [{"gateway_listener": "https", "address": "0.0.0.0:8443"}],
                    "tls_secrets": list(names),
                }
            ],
            "distributor": {"certificate_file": "/a", "private_key_file": "/b", "client_ca_file": "/c"},
        }
    )


class Rig:
    """A fake API server, a client for it, and a reader of the named Secrets."""

    def __init__(self, tmp_path: Path, *names: str) -> None:
        self.fake = FakeKube()
        self.tmp_path = tmp_path
        self.names = names
        self.changes: list[tuple[str, str]] = []
        self.metrics = ControllerMetrics("test")

    async def __aenter__(self) -> Rig:
        await self.fake.start()
        token = self.tmp_path / "token"
        token.write_text("t")
        self.client = KubeClient(self.fake.url, TokenSource(token))
        self.tls = TlsSecrets(self.client, settings(*self.names), self.metrics, lambda ns, n: self.changes.append((ns, n)))
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.client.aclose()
        await self.fake.stop()


def test_a_certificate_chain_and_a_key_have_the_right_shape(pair: tuple[bytes, bytes]) -> None:
    certificate, key = pair
    assert shape(certificate, key)
    assert shape(certificate + b"\n" + certificate, key)  # a chain
    assert shape(b"\n" + certificate + b"\n\n", key + b"\n")


def test_every_other_shape_is_refused(pair: tuple[bytes, bytes]) -> None:
    certificate, key = pair
    begin, end = b"-----BEGIN ", b"-----END "
    cases = {
        "empty cert": (b"", key),
        "empty key": (certificate, b""),
        "key in the cert slot": (key, certificate),
        "two keys": (certificate, key + key),
        "no cert block": (b"hello", key),
        "text between blocks": (certificate + b"note\n" + certificate, key),
        "text after the key": (certificate, key + b"trailing"),
        "encrypted key": (certificate, begin + b"ENCRYPTED PRIVATE KEY-----\nAAAA\n" + end + b"ENCRYPTED PRIVATE KEY-----\n"),
        "mismatched labels": (certificate, begin + b"RSA PRIVATE KEY-----\nAAAA\n" + end + b"EC PRIVATE KEY-----\n"),
        "not base64": (begin + b"CERTIFICATE-----\n!!!!\n" + end + b"CERTIFICATE-----\n", key),
        "empty body": (begin + b"CERTIFICATE-----\n\n" + end + b"CERTIFICATE-----\n", key),
        "too many certificates": (certificate * 17, key),
        "cert too large": (certificate + b" " * MAX_VALUE_BYTES, key),
        "key too large": (certificate, key + b" " * MAX_VALUE_BYTES),
    }
    for label, (crt, private) in cases.items():
        assert not shape(crt, private), label


def test_the_pin_ids_versions_and_digests_follow_the_design(pair: tuple[bytes, bytes]) -> None:
    certificate, key = pair
    state = parse("gateway-system", "public-tls", secret("public-tls", certificate, key))
    assert isinstance(state, Loaded)
    base = "s-" + hashlib.sha256(b"gateway-system/public-tls").hexdigest()[:24]
    assert base == secret_base("gateway-system", "public-tls")
    assert state.refs == SecretRefs(f"{base}-crt", f"{base}-key")
    crt, private = state.pins
    assert (crt.pin.secret_id, private.pin.secret_id) == (state.refs.certificate, state.refs.key)
    assert crt.value == certificate and private.value == key and crt.media_type == "application/x-pem-file"
    digest = hashlib.sha256(certificate).digest()
    assert crt.pin.sha256 == digest and crt.pin.version == int.from_bytes(digest[:8], "big")
    assert str(crt.pin.version) != str(private.pin.version)


def test_a_changed_value_is_a_new_version_and_an_unchanged_one_is_the_same(pair: tuple[bytes, bytes]) -> None:
    certificate, key = pair
    one = parse("gateway-system", "t", secret("t", certificate, key))
    again = parse("gateway-system", "t", secret("t", certificate, key))
    other = parse("gateway-system", "t", secret("t", certificate + b"\n", key + b"\n"))
    assert isinstance(one, Loaded) and isinstance(again, Loaded) and isinstance(other, Loaded)
    assert one == again and one.pins[0].pin.version == again.pins[0].pin.version
    assert one.pins[0].pin.version != other.pins[0].pin.version


def test_the_wrong_type_keys_or_encoding_is_certificate_invalid(pair: tuple[bytes, bytes]) -> None:
    certificate, key = pair
    bad = [
        secret("t", certificate, key, kind="Opaque"),
        secret("t", certificate, key, **{"ca.crt": b64(b"x")}),
        {"type": "kubernetes.io/tls", "metadata": {"name": "t"}},
        {"type": "kubernetes.io/tls", "data": {"tls.crt": "!!!", "tls.key": "!!!"}},
        {"type": "kubernetes.io/tls", "data": {"tls.crt": 5, "tls.key": None}},
        {"type": "kubernetes.io/tls", "data": ["tls.crt"]},
    ]
    for obj in bad:
        assert parse("gateway-system", "t", obj) == CERTIFICATE_INVALID, obj


def test_the_bundle_limit_is_the_nodes() -> None:
    assert MAX_BUNDLE_BYTES == 3 * 1024 * 1024 and MAX_VALUE_BYTES == 1024 * 1024
    small = Loaded(SecretRefs("a", "b"), (HeldPin(_ref(), "m", b"x" * 10), HeldPin(_ref(), "m", b"y" * 10)))
    big = Loaded(SecretRefs("a", "b"), (HeldPin(_ref(), "m", b"x" * MAX_VALUE_BYTES), HeldPin(_ref(), "m", b"y" * MAX_VALUE_BYTES)))
    assert bundle_within_limit([small, small]) and bundle_within_limit([big])
    assert not bundle_within_limit([big, big])


def _ref() -> Any:
    from gateway_controller.tls_secrets import HeldRef

    return HeldRef("x", 1, b"")


def test_a_poll_reads_each_named_secret_and_reports_a_change_once(tmp_path: Path, pair: tuple[bytes, bytes]) -> None:
    certificate, key = pair

    async def scenario() -> None:
        async with Rig(tmp_path, "public-tls") as rig:
            rig.fake.apply(SECRETS, secret("public-tls", certificate, key))
            rig.fake.apply(SECRETS, secret("unlisted", certificate, key))
            assert not rig.tls.known("gateway-system", ["public-tls"])
            await rig.tls.poll_once()
            await rig.tls.poll_once()
            assert rig.tls.known("gateway-system", ["public-tls"]) and rig.changes == [("gateway-system", "public-tls")]
            assert isinstance(rig.tls.states("gateway-system", ["public-tls"])["public-tls"], Loaded)
            reads = [r.path for r in rig.fake.seen("GET") if "secrets" in r.path]
            assert reads == ["/api/v1/namespaces/gateway-system/secrets/public-tls"] * 2
            text = rig.metrics.render()
            assert 'gateway_controller_secret_reads_total{result="ok"} 2' in text and "gateway_controller_tls_secrets_loaded 1" in text

    asyncio.run(scenario())


def test_each_read_logs_secret_read_with_its_result_and_never_the_name(tmp_path: Path, pair: tuple[bytes, bytes], capsys: pytest.CaptureFixture[str]) -> None:
    certificate, key = pair

    async def scenario() -> None:
        async with Rig(tmp_path, "public-tls", "gone-tls") as rig:
            rig.fake.apply(SECRETS, secret("public-tls", certificate, key))
            await rig.tls.poll_once()

    asyncio.run(scenario())
    lines = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line.startswith("{")]
    reads = [line for line in lines if line["event"] == "secret_read"]
    assert sorted(line["result"] for line in reads) == ["missing", "ok"]
    assert all(set(line) == {"ts", "level", "event", "result"} for line in reads), "no name, no namespace, no value"
    assert {line["result"]: line["level"] for line in reads} == {"ok": "info", "missing": "warn"}


def test_a_changed_secret_is_reported_and_replaced(tmp_path: Path, pair: tuple[bytes, bytes]) -> None:
    certificate, key = pair

    async def scenario() -> None:
        async with Rig(tmp_path, "public-tls") as rig:
            rig.fake.apply(SECRETS, secret("public-tls", certificate, key))
            await rig.tls.poll_once()
            rig.fake.apply(SECRETS, secret("public-tls", certificate + b"\n", key))
            await rig.tls.poll_once()
            assert len(rig.changes) == 2
            state = rig.tls.states("gateway-system", ["public-tls"])["public-tls"]
            assert isinstance(state, Loaded) and state.pins[0].value == certificate + b"\n"

    asyncio.run(scenario())


def test_missing_forbidden_invalid_and_oversized_secrets_get_their_codes(tmp_path: Path, pair: tuple[bytes, bytes]) -> None:
    certificate, key = pair

    async def scenario() -> None:
        async with Rig(tmp_path, "opaque", "absent", "denied", "huge") as rig:
            rig.fake.apply(SECRETS, secret("opaque", certificate, key, kind="Opaque"))
            rig.fake.apply(SECRETS, secret("denied", certificate, key))
            rig.fake.fail("GET", "/api/v1/namespaces/gateway-system/secrets/denied", 403, "Forbidden", count=1)
            rig.fake.apply(SECRETS, secret("huge", certificate, b"A" * (5 * 1024 * 1024)))
            await rig.tls.poll_once()
            states = rig.tls.states("gateway-system", ["opaque", "absent", "denied", "huge"])
            assert states == {"opaque": CERTIFICATE_INVALID, "absent": CERTIFICATE_INVALID, "denied": SECRET_FORBIDDEN, "huge": CERTIFICATE_INVALID}
            text = rig.metrics.render()
            for result in ("invalid", "missing", "forbidden", "too_large"):
                assert f'gateway_controller_secret_reads_total{{result="{result}"}} 1' in text, result

    asyncio.run(scenario())


def test_a_value_over_the_limit_is_too_large_and_is_never_decoded(tmp_path: Path, pair: tuple[bytes, bytes], monkeypatch: pytest.MonkeyPatch) -> None:
    certificate, key = pair
    decoded: list[int] = []
    real = base64.b64decode

    def watching(value: Any, *args: Any, **kwargs: Any) -> bytes:
        decoded.append(len(value))
        return real(value, *args, **kwargs)

    async def scenario() -> None:
        async with Rig(tmp_path, "big", "edge", "fine") as rig:
            rig.fake.apply(SECRETS, secret("big", certificate, b"A" * (2 * 1024 * 1024)))  # about 2.8 MiB of base64, under the response cap
            rig.fake.apply(SECRETS, secret("edge", certificate, key + b" " * (MAX_VALUE_BYTES - len(key) + 1)))
            rig.fake.apply(SECRETS, secret("fine", certificate, key))
            monkeypatch.setattr("gateway_controller.tls_secrets.base64.b64decode", watching)
            await rig.tls.poll_once()
            states = rig.tls.states("gateway-system", ["big", "edge", "fine"])
            assert states["big"] == CERTIFICATE_INVALID and states["edge"] == CERTIFICATE_INVALID and isinstance(states["fine"], Loaded)
            text = rig.metrics.render()
            assert 'gateway_controller_secret_reads_total{result="too_large"} 1' in text  # "big": the length says so before any decoding
            assert 'gateway_controller_secret_reads_total{result="invalid"} 1' in text  # "edge": within the text limit, refused by the shape
            assert max(decoded) <= len(b64(b"x" * MAX_VALUE_BYTES))  # no oversized text was ever decoded

    asyncio.run(scenario())


def test_the_encoded_size_check_matches_the_decoded_limit() -> None:
    limit = len(b64(b"x" * MAX_VALUE_BYTES))
    assert not oversized({"data": {"tls.crt": "A" * limit, "tls.key": "A" * limit}})
    assert oversized({"data": {"tls.crt": "A" * (limit + 4), "tls.key": "A"}})
    assert not oversized({"data": {"tls.crt": 5, "tls.key": None}}) and not oversized({})


def test_a_failing_callback_does_not_stop_the_other_reads_and_is_logged_by_type(tmp_path: Path, pair: tuple[bytes, bytes], capsys: pytest.CaptureFixture[str]) -> None:
    certificate, key = pair

    async def scenario() -> None:
        async with Rig(tmp_path, "one", "two") as rig:
            rig.fake.apply(SECRETS, secret("one", certificate, key))
            rig.fake.apply(SECRETS, secret("two", certificate + b"\n", key))

            def failing(namespace: str, name: str) -> None:
                raise RuntimeError(CANARY)

            rig.tls._on_change = failing
            with pytest.raises(RuntimeError):
                await rig.tls.poll_once()
            assert rig.tls.known("gateway-system", ["one", "two"]) and "gateway_controller_tls_secrets_loaded 2" in rig.metrics.render()

    asyncio.run(scenario())
    logged = capsys.readouterr().err
    assert "RuntimeError" in logged and CANARY not in logged


def test_a_burst_of_slow_secret_reads_never_delays_a_lease_or_a_list(tmp_path: Path, pair: tuple[bytes, bytes]) -> None:
    certificate, key = pair
    reads = MAX_PARALLEL_READS * 2

    async def scenario() -> None:
        names = tuple(f"s{i}" for i in range(reads))
        async with Rig(tmp_path, *names[:32]) as rig:
            for name in names:
                rig.fake.apply(SECRETS, secret(name, certificate, key))
            rig.fake.apply("/apis/coordination.k8s.io/v1/leases", {"apiVersion": "coordination.k8s.io/v1", "kind": "Lease", "metadata": {"name": "leader", "namespace": "gateway-system"}, "spec": {}})
            rig.fake.hold("/api/v1/namespaces/gateway-system/secrets/")
            burst = [asyncio.ensure_future(rig.client.get(KUBE_SECRETS.at("gateway-system"), name)) for name in names]
            try:
                loop = asyncio.get_running_loop()
                deadline = loop.time() + 10
                while len([r for r in rig.fake.seen("GET") if "/secrets/" in r.path]) < SECRET_POOL_SIZE:
                    assert loop.time() < deadline, "the Secret reads did not start"
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0.1)
                assert len([r for r in rig.fake.seen("GET") if "/secrets/" in r.path]) == SECRET_POOL_SIZE  # the rest wait for a connection of their own pool
                assert not any(task.done() for task in burst)
                # a Lease renewal (control pool) and a list (watch pool) are served at once while every Secret read is stuck
                lease = await asyncio.wait_for(rig.client.get(LEASES.at("gateway-system"), "leader"), 2)
                page = await asyncio.wait_for(rig.client.list(PODS), 2)
                assert lease["metadata"]["name"] == "leader" and page.items == []
            finally:
                rig.fake.release()
                await asyncio.gather(*burst, return_exceptions=True)

    assert MAX_PARALLEL_READS == SECRET_POOL_SIZE
    asyncio.run(scenario())


def test_an_outage_keeps_the_last_state_and_a_secret_that_goes_away_is_reported(tmp_path: Path, pair: tuple[bytes, bytes]) -> None:
    certificate, key = pair

    async def scenario() -> None:
        async with Rig(tmp_path, "public-tls") as rig:
            rig.fake.apply(SECRETS, secret("public-tls", certificate, key))
            await rig.tls.poll_once()
            before = rig.tls.states("gateway-system", ["public-tls"])
            rig.fake.fail("GET", "/api/v1/namespaces/gateway-system/secrets/public-tls", 503, "ServiceUnavailable", count=1)
            await rig.tls.poll_once()
            assert rig.tls.states("gateway-system", ["public-tls"]) == before and len(rig.changes) == 1
            assert 'gateway_controller_secret_reads_total{result="unavailable"} 1' in rig.metrics.render()
            rig.fake.remove(SECRETS, "gateway-system", "public-tls")
            await rig.tls.poll_once()
            assert rig.tls.states("gateway-system", ["public-tls"]) == {"public-tls": CERTIFICATE_INVALID} and len(rig.changes) == 2
            assert rig.tls.loaded() == 0

    asyncio.run(scenario())


def test_the_loop_polls_until_stopped(tmp_path: Path, pair: tuple[bytes, bytes]) -> None:
    certificate, key = pair

    async def scenario() -> None:
        async with Rig(tmp_path, "public-tls") as rig:
            rig.fake.apply(SECRETS, secret("public-tls", certificate, key))
            stop = asyncio.Event()
            task = asyncio.ensure_future(rig.tls.run(stop, interval=0.05))

            def reads() -> int:
                return len([r for r in rig.fake.seen("GET") if "secrets" in r.path])

            deadline = asyncio.get_running_loop().time() + 10
            while reads() < 3:  # event-driven: a slow runner only takes longer
                assert asyncio.get_running_loop().time() < deadline, "the loop did not poll three times"
                await asyncio.sleep(0.01)
            stop.set()
            await asyncio.wait_for(task, 2)

    asyncio.run(scenario())


def test_forget_drops_every_value_that_was_held(tmp_path: Path, pair: tuple[bytes, bytes]) -> None:
    certificate, key = pair

    async def scenario() -> None:
        async with Rig(tmp_path, "public-tls") as rig:
            rig.fake.apply(SECRETS, secret("public-tls", certificate, key))
            await rig.tls.poll_once()
            assert rig.tls.loaded() == 1 and rig.tls.known("gateway-system", ("public-tls",))
            rig.tls.forget()
            assert rig.tls.loaded() == 0 and not rig.tls.known("gateway-system", ("public-tls",))
            assert "gateway_controller_tls_secrets_loaded 0" in rig.metrics.render()

    asyncio.run(scenario())


def test_the_settings_refuse_more_than_32_secrets_in_one_set() -> None:
    with pytest.raises(ConfigError, match="at most 32"):
        settings(*[f"s{i}" for i in range(33)])


def test_the_reader_refuses_more_than_64_secrets_in_all() -> None:
    loaded = settings("a")
    many = replace(loaded, sets=tuple(replace(loaded.sets[0], gateway_name=f"g{i}", tls_secrets=tuple(f"s{i}-{j}" for j in range(32))) for i in range(3)))
    with pytest.raises(ValueError, match="more TLS Secrets"):
        TlsSecrets(object(), many, ControllerMetrics("test"))  # type: ignore[arg-type]


def test_no_value_reaches_a_log_a_metric_a_repr_or_an_error(tmp_path: Path, pair: tuple[bytes, bytes], capsys: pytest.CaptureFixture[str]) -> None:
    certificate, key = pair
    noisy_key = key.replace(b"\n", f"\n{CANARY}\n".encode(), 1)  # a PEM line that is not valid base64

    async def scenario() -> str:
        async with Rig(tmp_path, "bad", "good") as rig:
            rig.fake.apply(SECRETS, secret("bad", certificate, noisy_key))
            rig.fake.apply(SECRETS, secret("good", certificate + b"\n", key))
            await rig.tls.poll_once()
            good = rig.tls.states("gateway-system", ["good"])["good"]
            assert isinstance(good, Loaded)
            shown = [repr(good), str(good), repr(good.pins), str(good.pins), *(f"{form(pin)} {form(pin.pin)}" for pin in good.pins for form in (repr, str))]
            return capsys.readouterr().err + rig.metrics.render() + " ".join(shown) + str(rig.tls.states("gateway-system", ["bad", "good"]))

    rendered = asyncio.run(scenario())
    pem_line = key.decode().splitlines()[1]
    digest = hashlib.sha256(certificate + b"\n").hexdigest()
    key_digest = hashlib.sha256(key).digest()
    needles = [CANARY, pem_line, pem_line[:20], digest, b64(key)[:24]]
    needles += [repr(key_digest), repr(key_digest[:8]), key_digest.hex(), key_digest[:8].hex(), str(int.from_bytes(key_digest[:8], "big"))]
    needles += [repr(key[:8]), key[:8].hex()]
    for needle in needles:
        assert needle not in rendered, needle
