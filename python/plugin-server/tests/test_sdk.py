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


# ---------------------------------------------------------------------------
# Wire limits the Rust client enforces (crates/gateway-lua/src/output.rs and
# crates/gateway-runtime/src/python_plugin/output.rs). The numbers below are
# repeated on purpose: a change on either side must fail here.
# ---------------------------------------------------------------------------

from gateway_plugin_sdk import types as sdk_types  # noqa: E402


def test_the_limits_are_the_ones_the_client_uses() -> None:
    assert sdk_types.MAX_MUTATIONS == 32
    assert sdk_types.MAX_VALUES_PER_MUTATION == 16
    assert sdk_types.MAX_NAME_BYTES == 128
    assert sdk_types.MAX_VALUE_BYTES == 4096
    assert sdk_types.MAX_MUTATION_BYTES == 16 * 1024
    assert sdk_types.MAX_REJECT_BODY_BYTES == 4096
    assert sdk_types.MAX_REJECT_HEADERS == 8
    assert sdk_types.MAX_REJECT_HEADER_VALUE_BYTES == 1024


@pytest.mark.parametrize("name", ["x:y", "x(y)", "x-\u00e9", "x/y", "x,y", 'x"y', "x\x00", "x\x7f"])
def test_a_name_that_is_not_a_header_token_is_refused(name: str) -> None:
    with pytest.raises(ValueError):
        Mutation.set(name, "v")
    with pytest.raises(ValueError):
        Mutation.remove(name)


def test_every_token_character_is_a_valid_name() -> None:
    name = "!#$%&'*+-.^_`|~aZ09"
    assert Mutation.set(name, "v").name == name.lower()


def test_a_name_is_at_most_128_bytes() -> None:
    assert Mutation.set("a" * 128, "v").name == "a" * 128
    with pytest.raises(ValueError):
        Mutation.set("a" * 129, "v")


@pytest.mark.parametrize("value", ["a\r\nb: c", "a\nb", "a\rb", "caf\u00e9", "a\x00b", "a\x7fb", "\x1b"])
def test_a_value_with_a_forbidden_character_is_refused(value: str) -> None:
    with pytest.raises(ValueError):
        Mutation.set("x-a", value)
    with pytest.raises(ValueError):
        Mutation.append("x-a", "ok", value)


def test_a_value_may_hold_space_tab_and_visible_ascii() -> None:
    value = "a b\tc" + "".join(chr(c) for c in range(0x21, 0x7F))
    assert Mutation.set("x-a", value).values == (value,)


def test_a_value_is_at_most_4096_bytes() -> None:
    assert Mutation.set("x-a", "v" * 4096).values == ("v" * 4096,)
    with pytest.raises(ValueError):
        Mutation.set("x-a", "v" * 4097)


def test_a_mutation_has_at_most_16_values() -> None:
    assert len(Mutation.append("x-a", *["v"] * 16).values) == 16
    with pytest.raises(ValueError):
        Mutation.append("x-a", *["v"] * 17)


def test_a_continue_has_at_most_32_mutations() -> None:
    one = Mutation.set("x-a", "1")
    assert len(Continue([one] * 32).mutations) == 32
    with pytest.raises(ValueError):
        Continue([one] * 33)


def test_a_continue_is_at_most_16_kib_of_names_and_values() -> None:
    # Four mutations of a 1-byte name and a 4095-byte value are exactly 16384 bytes.
    ok = [Mutation.set("a", "v" * 4095)] * 4
    assert sum(len(m.name) + sum(map(len, m.values)) for m in ok) == 16 * 1024
    assert len(Continue(ok).mutations) == 4
    with pytest.raises(ValueError):
        Continue([*ok, Mutation.set("a", "v")])


def test_a_continue_counts_the_lowercased_name_bytes() -> None:
    chunk = [Mutation.set("a" * 128, "v" * 4096)] * 3  # 3 * (128 + 4096) = 12672 bytes
    assert len(Continue(chunk).mutations) == 3
    with pytest.raises(ValueError):
        Continue([*chunk, Mutation.set("a" * 128, "v" * 4096)])


def test_a_directly_built_mutation_is_checked_and_normalised() -> None:
    assert Mutation("set", "X-A", ["v"]) == Mutation("set", "x-a", ("v",))  # type: ignore[arg-type]
    for bad in (
        lambda: Mutation("bogus", "x-a", ("v",)),  # type: ignore[arg-type]
        lambda: Mutation("remove", "x-a", ("v",)),
        lambda: Mutation("set", "x-a", ()),
        lambda: Mutation("set", "x-a", ("a\r\nb",)),
        lambda: Mutation("set", "x:a", ("v",)),
        lambda: Mutation("set", "x-a", [1]),  # type: ignore[arg-type]
        lambda: Mutation("set", "x-a", "v"),  # type: ignore[arg-type]
    ):
        with pytest.raises(ValueError):
            bad()


def test_a_replaced_mutation_is_checked_again() -> None:
    with pytest.raises(ValueError):
        dataclasses.replace(Mutation.set("x-a", "v"), name="x:a")


# --- Reject -----------------------------------------------------------------


@pytest.mark.parametrize("status", [399, 500, 0, -1, 200])
def test_a_reject_status_outside_400_to_499_is_refused(status: int) -> None:
    with pytest.raises(ValueError):
        Reject(status)


@pytest.mark.parametrize("status", [400, 499])
def test_a_reject_status_at_the_edge_is_accepted(status: int) -> None:
    assert Reject(status).status == status


def test_a_reject_status_must_be_an_int() -> None:
    for status in (True, 400.0, "400", None):
        with pytest.raises(ValueError):
            Reject(status)  # type: ignore[arg-type]


def test_a_reject_body_is_counted_in_bytes() -> None:
    assert len(Reject(400, b"x" * 4096).body) == 4096
    assert len(Reject(400, "\u00e9" * 2048).body) == 4096  # two bytes each
    with pytest.raises(ValueError):
        Reject(400, b"x" * 4097)
    with pytest.raises(ValueError):
        Reject(400, "\u00e9" * 2049)  # 4098 bytes though only 2049 characters


def test_a_reject_body_is_bytes_or_text_and_nothing_else() -> None:
    assert Reject(400, bytearray(b"ab")).body == b"ab"
    assert Reject(400, memoryview(b"ab")).body == b"ab"
    for bad in (5, None, [1, 2], 1.5):
        with pytest.raises(TypeError):
            Reject(400, bad)  # type: ignore[arg-type]


def test_a_reject_has_at_most_8_headers_and_the_limit_is_its_own_check() -> None:
    # Eight is accepted by the count; the name rules then allow each of the three names once,
    # so the count is tested with a list the duplicate rule would also refuse.
    with pytest.raises(ValueError, match="at most 8"):
        Reject(400, "", [("retry-after", "1")] * 9)
    with pytest.raises(ValueError, match="at most 8"):
        Reject(400, "", [("x-other", "1")] * 9)  # the count is checked before any name
    with pytest.raises(ValueError, match="more than once"):
        Reject(400, "", [("retry-after", "1")] * 8)


def test_a_reject_header_name_may_not_repeat() -> None:
    with pytest.raises(ValueError):
        Reject(400, "", [("retry-after", "1"), ("Retry-After", "2")])
    with pytest.raises(ValueError):
        Reject(400, "", [("content-type", "application/json"), ("CONTENT-TYPE", "application/json")])
    three = Reject(400, "", [("content-type", "application/json"), ("retry-after", "1"), ("www-authenticate", "Basic")])
    assert len(three.headers) == 3


def test_a_reject_header_value_is_at_most_1024_bytes() -> None:
    assert len(Reject(401, "", [("www-authenticate", "a" * 1024)]).headers[0][1]) == 1024
    with pytest.raises(ValueError):
        Reject(401, "", [("www-authenticate", "a" * 1025)])


@pytest.mark.parametrize("value", ["1\r\nx: y", "Basic realm=\u00e9", "a\tb", "a\x00b", "a\x7fb", "\n"])
def test_a_reject_header_value_is_visible_ascii_or_space(value: str) -> None:
    with pytest.raises(ValueError):
        Reject(401, "", [("www-authenticate", value)])


def test_a_reject_header_value_is_a_string() -> None:
    for bad in (5, b"1", None):
        with pytest.raises(TypeError):
            Reject(429, "", [("retry-after", bad)])  # type: ignore[list-item]
    with pytest.raises(TypeError):
        Reject(429, "", [(5, "1")])  # type: ignore[list-item]
    with pytest.raises(TypeError):
        Reject(429, "", "retry-after")  # type: ignore[arg-type]


def test_a_replaced_reject_is_checked_again() -> None:
    with pytest.raises(ValueError):
        dataclasses.replace(Reject(400), status=500)


# --- Unicode and other edges ---------------------------------------------------


def test_lowercasing_is_ascii_only_like_the_gateway() -> None:
    kelvin = "x-\u212a"  # lower() would give "x-k"
    headers = Headers([(kelvin, ["1"]), ("x-k", ["2"])])
    assert headers["x-k"] == ("2",)
    assert headers[kelvin] == ("1",)
    assert headers.first("x-\u212a") == "1"
    assert Headers([("x-k", ["2"])]).first(kelvin) is None
    assert kelvin not in Headers([("x-k", ["2"])])
    with pytest.raises(ValueError):
        Mutation.set(kelvin, "v")
    with pytest.raises(ValueError):
        Reject(400, "", [("retry-after\u212a", "1")])


def test_a_bare_string_is_not_a_list_of_header_values() -> None:
    with pytest.raises(TypeError):
        Headers([("a", "xyz")])  # type: ignore[list-item]
    with pytest.raises(TypeError):
        Headers([("a", b"xyz")])  # type: ignore[list-item]
    with pytest.raises(TypeError):
        Headers([(1, ["x"])])  # type: ignore[list-item]


def test_first_of_a_header_without_values_is_the_default() -> None:
    headers = Headers([("a", [])])
    assert "a" in headers and len(headers) == 1 and headers["a"] == ()
    assert headers.first("a") is None
    assert headers.first("a", "d") == "d"


def test_a_name_that_is_not_text_is_a_key_error() -> None:
    headers = Headers([("a", ["1"])])
    for key in (3, None, b"a"):
        with pytest.raises(KeyError):
            headers[key]  # type: ignore[index]
    assert headers.first(3) is None  # type: ignore[arg-type]
    assert headers.get(3) is None  # type: ignore[call-overload]


def test_a_request_has_no_hash_on_purpose() -> None:
    request = Request("GET", "/p", "r1", "id1", Headers(), {})
    with pytest.raises(TypeError):
        hash(request)
    assert request == Request("GET", "/p", "r1", "id1", Headers(), {})


def test_the_reprs_of_answers_never_show_a_value_or_a_body() -> None:
    sentinel = "answer-sentinel"
    mutation = Mutation.set("x-a", sentinel)
    texts = [
        repr(mutation),
        repr(Continue([mutation])),
        repr(Reject(401, sentinel, [("www-authenticate", sentinel)])),
    ]
    for text in texts:
        assert sentinel not in text
    assert "x-a" in texts[0]


# --- the decorator ---------------------------------------------------------------


def test_a_marked_handler_is_returned_unchanged_and_still_awaitable() -> None:
    import asyncio

    async def handler(request: Request) -> Continue:
        return Continue([Mutation.set("x-a", request.method)])

    assert before_upstream(handler) is handler
    request = Request("GET", "/p", "r1", "id1", Headers(), {})
    assert asyncio.run(handler(request)) == Continue([Mutation.set("x-a", "GET")])


def test_a_bound_async_method_is_accepted() -> None:
    class Plugin:
        async def handle(self, request: Request) -> Continue:
            return Continue()

    plugin = Plugin()
    assert before_upstream(plugin.handle) == plugin.handle
    assert hook_of(plugin.handle) == "before_upstream"


def test_an_async_callable_object_is_accepted() -> None:
    class Handler:
        async def __call__(self, request: Request) -> Continue:
            return Continue()

    handler = Handler()
    assert before_upstream(handler) is handler
    assert hook_of(handler) == "before_upstream"


def test_anything_else_gets_a_clear_type_error() -> None:
    class SyncCallable:
        def __call__(self, request: Request) -> Continue:
            return Continue()

    class Slotted:
        __slots__ = ()

        async def __call__(self, request: Request) -> Continue:
            return Continue()

    class Plugin:
        def handle(self, request: Request) -> Continue:
            return Continue()

    for bad in (SyncCallable(), Slotted(), Plugin().handle, 5, None, len):
        with pytest.raises(TypeError, match="async"):
            before_upstream(bad)  # type: ignore[type-var]
