import pytest

from conftest import load_script

mod = load_script("nextdns")
pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "value,expected",
    [
        ("Example.COM", "example.com"),
        ("https://www.example.com/a?b=c", "www.example.com"),
        ("example.com:8443", "example.com"),
        ("*.example.com", "example.com"),
        (".example.com.", "example.com"),
        ("zip", "zip"),
        ("bücher.example", "xn--bcher-kva.example"),
        ("_dmarc.example.com", "_dmarc.example.com"),
    ],
)
def test_clean_domain(value, expected):
    assert mod.clean_domain(value) == expected


@pytest.mark.parametrize("value", ["", "https://", "a b.com", "a..b"])
def test_clean_domain_rejects(value):
    with pytest.raises(SystemExit, match="not a domain"):
        mod.clean_domain(value)


@pytest.mark.parametrize(
    "value,expected",
    [("true", True), ("off", False), ("604800", 604800), ("null", None), ("eu", "eu"), ("[1]", [1])],
)
def test_parse_value(value, expected):
    result = mod.parse_value(value)
    assert result == expected and type(result) is type(expected)


def test_nest():
    assert mod.nest(["drop.ip=true", "drop.domain=false", "retention=3600"]) == {
        "drop": {"ip": True, "domain": False},
        "retention": 3600,
    }


def test_redact_hides_the_linked_ip_token_at_any_depth():
    data = {"data": [{"setup": {"linkedIp": {"updateToken": "s3cret", "ip": "192.0.2.1"}}}]}
    out = mod.redact(data)
    assert out["data"][0]["setup"]["linkedIp"] == {"updateToken": "[hidden]", "ip": "192.0.2.1"}
    assert data["data"][0]["setup"]["linkedIp"]["updateToken"] == "s3cret"


def test_hourly_rate_ignores_hours_before_the_first_query():
    series = [{"queries": [0, 0, 10, 30]}, {"queries": [0, 0, 0, 20]}]
    assert mod.hourly_rate(series) == (60, 2, 30.0)


def test_hourly_rate_without_data():
    assert mod.hourly_rate([]) == (0, 0, 0.0)
