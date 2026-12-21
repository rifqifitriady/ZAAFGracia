"""The decorator that marks a plugin's handler."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from typing import TypeVar

from .types import Continue, Reject, Request

HOOK_ATTRIBUTE = "__gateway_hook__"
BEFORE_UPSTREAM = "before_upstream"

Handler = Callable[[Request], Awaitable[Continue | Reject]]
H = TypeVar("H", bound=Handler)


def before_upstream(handler: H) -> H:
    """Marks `handler` as the plugin's `before_upstream` hook.

    The handler must be an `async def` taking one `Request`. It runs on the
    server's event loop, so it must not block (no `time.sleep`, no blocking
    I/O, no long CPU loop: the watchdog restarts a server whose loop stalls)
    and it must not swallow `asyncio.CancelledError`, which is how the gateway
    stops a call that passed its deadline. A synchronous handler is refused.
    """
    if not inspect.iscoroutinefunction(handler):
        raise TypeError("a before_upstream handler must be an `async def`")
    setattr(handler, HOOK_ATTRIBUTE, BEFORE_UPSTREAM)
    return handler


def hook_of(obj: object) -> str | None:
    """The hook name a callable was marked with, or None."""
    value = getattr(obj, HOOK_ATTRIBUTE, None)
    return value if isinstance(value, str) else None
