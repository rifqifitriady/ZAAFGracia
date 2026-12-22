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


class HandlerError(TypeError):
    """The decorator refused a handler. Its message is fixed text that names no plugin data,
    so the server may show it when it reports why a plugin failed to load."""


def is_async_handler(handler: object) -> bool:
    """Whether `handler` is a coroutine function, or an object whose class defines `async def __call__`."""
    if inspect.iscoroutinefunction(handler):
        return True
    # An instance whose class defines `async def __call__`. A class itself, a
    # function or a method is judged above, not by `type(...).__call__`.
    if inspect.isroutine(handler) or inspect.isclass(handler):
        return False
    return inspect.iscoroutinefunction(getattr(type(handler), "__call__", None))


_is_async = is_async_handler


def before_upstream(handler: H) -> H:
    """Marks `handler` as the plugin's `before_upstream` hook.

    The handler is an `async def` function taking one `Request`, a bound
    `async def` method (the function is marked, so every instance of the class
    carries the mark) or an object whose class defines `async def __call__`.
    It runs on the server's event loop, so it must not block (no `time.sleep`,
    no blocking I/O, no long CPU loop: the watchdog restarts a server whose
    loop stalls) and it must not swallow `asyncio.CancelledError`, which is how
    the gateway stops a call that passed its deadline. Anything synchronous, or
    that cannot carry the mark, raises `HandlerError` (a `TypeError`).
    """
    if not is_async_handler(handler):
        raise HandlerError("a before_upstream handler must be an `async def` function, method or callable object")
    # A bound method forwards attribute reads to its function but takes no writes.
    target = getattr(handler, "__func__", handler) if inspect.ismethod(handler) else handler
    try:
        setattr(target, HOOK_ATTRIBUTE, BEFORE_UPSTREAM)
    except (AttributeError, TypeError) as error:
        raise HandlerError("this async handler cannot carry the before_upstream mark; use a plain `async def` function") from error
    return handler


def hook_of(obj: object) -> str | None:
    """The hook name a callable was marked with, or None."""
    value = getattr(obj, HOOK_ATTRIBUTE, None)
    return value if isinstance(value, str) else None
