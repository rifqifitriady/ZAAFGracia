"""The SDK a plugin author imports (C4 spec section 14)."""

from __future__ import annotations

import dataclasses

import pytest

from gateway_plugin_sdk import SDK_VERSION, Continue, Headers, Mutation, Reject, Request, before_upstream
from gateway_plugin_sdk.hook import hook_of


def test_the_sdk_version_is_the_one_the_gateway_checks() -> None:
    assert SDK_VERSION == "gateway.python/v1"


def test_headers_are_a_case_insensitive_read_only_multi_map() -> None:
    headers = Headers([("X-Forwarded", ["a", "b"]), ("x-forwarded", ["c"]), ("x-user", ["u1"])])
    assert headers["X-FORWARDED"] == ("a", "b", "c")
    assert headers.first("x-user") == "u1"
    assert headers.first("missing") is None
    assert headers.first("missing", "d") == "d"
    assert "X-User" in headers and "other" not in headers and 3 not in headers
    assert sorted(headers) == ["x-forwarded", "x-user"] and len(headers) == 2
    with pytest.raises(KeyError):
        headers["missing"]
    with pytest.raises(TypeError):
        headers["x-user"] = ("v",)  # type: ignore[index]


def test_a_repr_never_shows_a_header_value() -> None:
    headers = Headers([("x-user", ["header-sentinel"])])
    request = Request("GET", "/p", "r1", "id1", headers, {})
    assert "header-sentinel" not in repr(headers) and "header-sentinel" not in repr(request)


def test_a_request_is_frozen() -> None:
    request = Request("GET", "/p", "r1", "id1", Headers(), {"k": 1})
    with pytest.raises(dataclasses.FrozenInstanceError):
        request.path = "/other"  # type: ignore[misc]


def test_mutations_lowercase_the_name_and_keep_the_values() -> None:
    assert Mutation.set("X-Tier", "gold", "a") == Mutation("set", "x-tier", ("gold", "a"))
    assert Mutation.append("x-via", "p") == Mutation("append", "x-via", ("p",))
    assert Mutation.remove("X-Old") == Mutation("remove", "x-old", ())


@pytest.mark.parametrize("name", ["", " x", "x y", "x\n"])
def test_a_bad_header_name_is_refused(name: str) -> None:
    with pytest.raises(ValueError):
        Mutation.set(name, "v")


def test_set_and_append_need_a_string_value() -> None:
    with pytest.raises(ValueError):
        Mutation.set("x-a")
    with pytest.raises(ValueError):
        Mutation.append("x-a", 1)  # type: ignore[arg-type]


def test_continue_takes_a_list_and_stores_a_tuple() -> None:
    answer = Continue([Mutation.set("x-a", "1")])
    assert answer.mutations == (Mutation.set("x-a", "1"),)
    assert Continue().mutations == ()
    with pytest.raises(TypeError):
        Continue(["x-a"])  # type: ignore[list-item]


def test_a_reject_is_checked_against_the_wire_limits() -> None:
    ok = Reject(403, "no", [("Content-Type", "application/json"), ("retry-after", "5")])
    assert ok.body == b"no" and ok.headers == (("content-type", "application/json"), ("retry-after", "5"))
    for bad in (
        lambda: Reject(200),
        lambda: Reject(500),
        lambda: Reject(True),  # type: ignore[arg-type]
        lambda: Reject(400, b"x" * 4097),
        lambda: Reject(400, "", [("x-other", "v")]),
        lambda: Reject(400, "", [("content-type", "text/html")]),
        lambda: Reject(400, "", [("retry-after", "1")] * 9),
    ):
        with pytest.raises(ValueError):
            bad()


def test_the_decorator_marks_an_async_handler_and_refuses_a_sync_one() -> None:
    @before_upstream
    async def handler(request: Request) -> Continue:
        return Continue()

    assert hook_of(handler) == "before_upstream"
    assert hook_of(len) is None

    with pytest.raises(TypeError):

        @before_upstream  # type: ignore[type-var]
        def sync(request: Request) -> Continue:
            return Continue()
