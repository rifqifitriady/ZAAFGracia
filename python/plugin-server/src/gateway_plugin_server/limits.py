"""Server-side limits (C4 spec section 14): concurrency, message sizes and the per-call deadline."""

from __future__ import annotations

import grpc

from .config import ServerConfig

# The gateway never asks for more than 1000 ms (`deadline_ms` maximum). A call with no
# usable deadline at all is still bounded by this.
MAX_CALL_SECONDS = 1.0

# The gateway reads a `Describe` answer under its own 1 MiB limit (not `max_response_bytes`), so the
# transport must be able to send that much; `Execute` answers are bounded by the servicer instead.
MAX_DESCRIBE_BYTES = 1 << 20


def call_budget(remaining_timeout_ms: int, grpc_remaining: float | None) -> float:
    """Seconds a handler may run: the smallest of the request's own
    `remaining_timeout_ms` (0 or a negative value means not set), the time left on the
    gRPC deadline and `MAX_CALL_SECONDS`. A deadline already passed gives 0. A NaN
    gRPC remainder is ignored (it never lowers the budget) and +inf is no bound."""
    budgets = [MAX_CALL_SECONDS]
    if remaining_timeout_ms > 0:
        budgets.append(remaining_timeout_ms / 1000)
    if grpc_remaining is not None:
        budgets.append(max(grpc_remaining, 0.0))
    return min(budgets)


def grpc_options(config: ServerConfig) -> list[tuple[str, int]]:
    """Channel arguments of the server. A request over `max_request_bytes` is answered
    `RESOURCE_EXHAUSTED` by gRPC itself. The `Execute` response limit is enforced by the
    servicer (a larger answer is a plugin bug, not a capacity problem), so the transport's
    send limit only has to fit a `Describe` answer."""
    return [
        ("grpc.max_receive_message_length", config.max_request_bytes),
        ("grpc.max_send_message_length", MAX_DESCRIBE_BYTES + 1024),
        ("grpc.so_reuseport", 0),
    ]


def new_server(config: ServerConfig) -> grpc.aio.Server:
    """A `grpc.aio` server that admits at most `max_in_flight` calls at once; the next
    one is answered `RESOURCE_EXHAUSTED`, which the gateway reads as `plugin_overloaded`."""
    return grpc.aio.server(
        maximum_concurrent_rpcs=config.max_in_flight,
        options=grpc_options(config),
    )
