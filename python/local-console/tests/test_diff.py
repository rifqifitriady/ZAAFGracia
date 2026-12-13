from __future__ import annotations

from zaaf_console.diff import diff, escape


def test_identical_documents_have_no_changes() -> None:
    assert diff({"a": [1, {"b": 2}]}, {"a": [1, {"b": 2}]}) == []


def test_changes_use_rfc6901_pointers() -> None:
    base = {"spec": {"routes": [{"id": "a", "hostnames": ["x"]}], "a/b": 1, "t~": 1}}
    draft = {"spec": {"routes": [{"id": "a", "hostnames": ["y", "z"]}], "a/b": 2, "new": True}}
    assert diff(base, draft) == [
        {"op": "replace", "pointer": "/spec/a~1b", "before": 1, "after": 2},
        {"op": "add", "pointer": "/spec/new", "after": True},
        {"op": "replace", "pointer": "/spec/routes/0/hostnames/0", "before": "x", "after": "y"},
        {"op": "add", "pointer": "/spec/routes/0/hostnames/1", "after": "z"},
        {"op": "remove", "pointer": "/spec/t~0", "before": 1},
    ]


def test_type_change_is_a_replace_even_when_values_compare_equal() -> None:
    assert diff({"a": 1}, {"a": True}) == [{"op": "replace", "pointer": "/a", "before": 1, "after": True}]
    assert diff({"a": [1]}, {"a": {"0": 1}}) == [
        {"op": "replace", "pointer": "/a", "before": [1], "after": {"0": 1}}
    ]


def test_removed_array_items() -> None:
    assert diff([1, 2, 3], [1]) == [
        {"op": "remove", "pointer": "/1", "before": 2},
        {"op": "remove", "pointer": "/2", "before": 3},
    ]


def test_escape_handles_tilde_before_slash() -> None:
    assert escape("~/") == "~0~1"
