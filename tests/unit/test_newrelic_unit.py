import argparse

import pytest

from conftest import load_script

mod = load_script("newrelic")
pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "document,expected",
    [
        ("{ actor { user { id } } }", False),
        ("query Q { a }", False),
        ("mutation { a }", True),
        ("mutation($id: ID!) { a(id: $id) }", True),
        ("query A { a } mutation B { b }", True),
        ("# a comment first\nmutation { a }", True),
        ("# mutation\n{ a }", False),
        ('{ a(q: "} mutation {") }', False),
        ('{ a(q: """ } mutation { """) }', False),
        ("{ mutation }", False),
        # A quote inside a comment must not hide what follows it.
        ('# "\nmutation { a } # "', True),
        ('# """\nmutation { a }\n# """', True),
        # GraphQL ends a comment at a carriage return too.
        ("# x\rmutation { a }", True),
        ('{ a(q: """ \\""" } mutation { """) }', False),
        ('{ a(q: "# not a comment") } mutation { b }', True),
        ("query($f: F = {a: 1}) @d(x: {y: 2}) { a }", False),
        ("fragment F on T { a } query { ...F }", False),
        # Anything not recognised as read-only counts as a write.
        ("subscription { a }", True),
        ("{ a } }  mutation { b", True),
        ('{ a(q: "unterminated) }', True),
        ("{ a", True),
        ("", True),
    ],
)
def test_is_mutation(document, expected):
    assert mod.is_mutation(document) is expected


@pytest.mark.parametrize(
    "value,expected",
    [("plain", "'plain'"), ("o'brien", r"'o\'brien'"), ("a\\", r"'a\\'")],
)
def test_nrql_quote(value, expected):
    assert mod.nrql_quote(value) == expected


@pytest.mark.parametrize(
    "value,expected",
    [("5", 5), ("-5", -5), ("1.5", 1.5), ("007", "007"), ("1.2.3", "1.2.3"), ("", ""), ("abc", "abc"),
     ("12345678901234567890", "12345678901234567890")],
)
def test_typed(value, expected):
    result = mod.typed(value)
    assert result == expected and type(result) is type(expected)


def test_parse_pairs_keeps_later_equals_signs():
    assert mod.parse_pairs(["a=b=c"], "x") == [("a", "b=c")]


@pytest.mark.parametrize("bad", ["novalue", "=x"])
def test_parse_pairs_rejects(bad):
    with pytest.raises(SystemExit):
        mod.parse_pairs([bad], "x")


def test_flatten_rows_drops_only_a_redundant_facet():
    assert mod.flatten_rows([{"facet": ["a", "b"], "x": "a", "y": "b", "count": 1}]) == [
        {"x": "a", "y": "b", "count": 1}
    ]
    assert mod.flatten_rows([{"facet": "a", "count": 1}]) == [{"facet": "a", "count": 1}]


def test_flatten_rows_formats_times():
    row = mod.flatten_rows([{"timestamp": 0, "beginTimeSeconds": 60}])[0]
    assert row == {"timestamp": "1970-01-01 00:00:00Z", "beginTimeSeconds": "1970-01-01 00:01:00Z"}


def test_paginate_follows_cursors_and_stops_at_limit(capsys):
    pages = {None: ([1, 2], "c"), "c": ([3], None)}
    assert mod.paginate(lambda c: pages[c]) == [1, 2, 3]
    assert mod.paginate(lambda c: pages[c], limit=2) == [1, 2]
    assert "more results exist" in capsys.readouterr().err


def test_naive_datetime():
    assert mod.naive_datetime("2026-01-31T22:00") == "2026-01-31T22:00:00"
    for bad in ("tomorrow", "2026-01-31T22:00:00+00:00"):
        with pytest.raises(argparse.ArgumentTypeError):
            mod.naive_datetime(bad)


def test_to_dashboard_input_round_trips_ids_and_strip_ids_removes_them():
    entity = {
        "name": "D", "description": None, "permissions": "PRIVATE", "variables": None,
        "pages": [{"guid": "PG", "name": "P", "description": None, "widgets": [{
            "id": "7", "title": "T", "description": None, "layout": {"column": 1, "row": 1},
            "link": None, "visualization": {"id": "viz.line"}, "linkedEntities": [{"guid": "E"}],
            "rawConfiguration": {"threshold": None}}]}],
    }  # fmt: skip
    out = mod.to_dashboard_input(entity)
    widget = out["pages"][0]["widgets"][0]
    assert out["pages"][0]["guid"] == "PG" and widget["id"] == "7"
    assert widget["linkedEntityGuids"] == ["E"] and "link" not in widget
    assert widget["rawConfiguration"] == {"threshold": None}
    stripped = mod.strip_ids(out)
    assert "guid" not in stripped["pages"][0] and "id" not in stripped["pages"][0]["widgets"][0]
    assert out["pages"][0]["guid"] == "PG"
