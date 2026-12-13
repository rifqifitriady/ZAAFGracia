"""gRPC through the gateway: all four call types, status and trailers,
deadlines and cancellation (spec section 3.3 and 3.5)."""

from __future__ import annotations

import time

import grpc
import pytest

from conftest import STREAM_TIMEOUTS, backend, make_config
from stream_upstreams import GRPC_SERVICE


def grpc_gateway(start_gateway, upstream, port):
    """h2c listener -> h2c upstream, one route for the test service."""
    config = make_config(
        port,
        [backend("grpc", upstream.address, protocol="HTTP2")],
        http2=True,
        timeouts=STREAM_TIMEOUTS,
        path_prefix=f"/{GRPC_SERVICE}",
    )
    return start_gateway(config)


def channel(gw) -> grpc.Channel:
    return grpc.insecure_channel(
        f"127.0.0.1:{gw.port}", options=[("grpc.default_authority", "api.localhost")]
    )


def method(ch: grpc.Channel, kind: str, name: str):
    return getattr(ch, kind)(f"/{GRPC_SERVICE}/{name}")


def test_grpc_unary(start_gateway, grpc_upstream, port):
    gw = grpc_gateway(start_gateway, grpc_upstream(), port)
    with channel(gw) as ch:
        assert method(ch, "unary_unary", "Unary")(b"hello", timeout=5) == b"hello"


def test_grpc_client_streaming(start_gateway, grpc_upstream, port):
    gw = grpc_gateway(start_gateway, grpc_upstream(), port)
    with channel(gw) as ch:
        reply = method(ch, "stream_unary", "ClientStream")(iter([b"a", b"b", b"c"]), timeout=5)
    assert reply == b"abc"


def test_grpc_server_streaming_survives_gaps_and_forwards_trailers(start_gateway, grpc_upstream, port):
    gw = grpc_gateway(start_gateway, grpc_upstream(gap=1.2), port)
    with channel(gw) as ch:
        call = method(ch, "unary_stream", "ServerStream")(b"3", timeout=10)
        assert list(call) == [b"msg-0", b"msg-1", b"msg-2"]
        assert call.code() == grpc.StatusCode.OK
        assert ("x-stream-trailer", "done") in call.trailing_metadata()


def test_grpc_bidi_streaming(start_gateway, grpc_upstream, port):
    gw = grpc_gateway(start_gateway, grpc_upstream(), port)

    def requests():
        for i in range(3):
            yield f"m{i}".encode()
            time.sleep(0.7)  # longer than upstream_header_ms

    with channel(gw) as ch:
        assert list(method(ch, "stream_stream", "Bidi")(requests(), timeout=10)) == [b"m0", b"m1", b"m2"]


def test_grpc_non_ok_status_in_trailers_is_not_rewritten(start_gateway, grpc_upstream, port):
    gw = grpc_gateway(start_gateway, grpc_upstream(), port)
    with channel(gw) as ch, pytest.raises(grpc.RpcError) as error:
        method(ch, "unary_unary", "Unary")(b"fail", timeout=5)
    assert error.value.code() == grpc.StatusCode.NOT_FOUND
    assert error.value.details() == "no such item"


def test_grpc_deadline_is_forwarded(start_gateway, grpc_upstream, port):
    upstream = grpc_upstream()
    gw = grpc_gateway(start_gateway, upstream, port)
    with channel(gw) as ch, pytest.raises(grpc.RpcError) as error:
        method(ch, "unary_unary", "Unary")(b"sleep:3000", timeout=1)
    assert error.value.code() == grpc.StatusCode.DEADLINE_EXCEEDED
    # The upstream saw the client's one-second deadline (grpc-timeout was
    # forwarded); without it `time_remaining()` would be None.
    assert upstream.deadlines and upstream.deadlines[0] is not None
    assert 0 < upstream.deadlines[0] <= 1.5


def test_grpc_client_cancellation_reaches_the_upstream(start_gateway, grpc_upstream, port):
    upstream = grpc_upstream()
    gw = grpc_gateway(start_gateway, upstream, port)
    with channel(gw) as ch:
        call = method(ch, "unary_unary", "Hang").future(b"", timeout=30)
        assert upstream.hang_started.wait(5)
        call.cancel()
        assert upstream.cancelled.wait(5), "upstream call was not cancelled"


def test_grpc_over_https_listener_and_tls_upstream(start_gateway, grpc_upstream, ca, port):
    """h2 via ALPN on both sides: gRPC needs HTTP/2, so this also proves the
    gateway offers `h2` to an HTTP2 TLS backend."""
    listener = ca.issue("gateway", ["api.localhost"])
    upstream_cert = ca.issue("upstream", ["grpc.upstream.test"])
    upstream = grpc_upstream(tls=(upstream_cert.cert_file, upstream_cert.key_file))
    tls_backend = backend(
        "grpc",
        upstream.address,
        protocol="HTTP2",
        tls={"enabled": True, "server_name": "grpc.upstream.test", "ca_file": str(ca.ca_file)},
    )
    gw = start_gateway(
        make_config(
            port,
            [tls_backend],
            http2=True,
            tls={"certificate_file": str(listener.cert_file), "private_key_file": str(listener.key_file)},
            path_prefix=f"/{GRPC_SERVICE}",
        )
    )
    credentials = grpc.ssl_channel_credentials(root_certificates=ca.ca_file.read_bytes())
    options = [("grpc.ssl_target_name_override", "api.localhost"), ("grpc.default_authority", "api.localhost")]
    with grpc.secure_channel(f"127.0.0.1:{gw.port}", credentials, options=options) as ch:
        assert method(ch, "unary_unary", "Unary")(b"secure", timeout=5) == b"secure"
