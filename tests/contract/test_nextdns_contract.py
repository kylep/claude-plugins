import json

import pytest

from conftest import load_script, requires_env, run_cli

mod = load_script("nextdns")
pytestmark = [pytest.mark.contract, requires_env("NEXTDNS_API_KEY")]


@pytest.fixture
def cli(monkeypatch, capsys):
    """Run a command against the first profile the key can see."""
    profile = mod.call("GET", "/profiles")["data"][0]["id"]
    monkeypatch.setenv("NEXTDNS_PROFILE", profile)

    def run(*args):
        run_cli(mod, args, monkeypatch)
        return capsys.readouterr().out

    return run


def test_live_config(cli):
    config = json.loads(cli("show"))
    assert {"security", "privacy", "parentalControl", "settings", "allowlist", "denylist"} <= set(config)
    assert config["setup"]["linkedIp"]["updateToken"] == "[hidden]"


@pytest.mark.parametrize("breakdown", mod.BREAKDOWNS)
def test_live_stats(cli, breakdown):
    for row in json.loads(cli("stats", breakdown, "--json")):
        assert "queries" in row


def test_live_top_logs_and_usage(cli):
    assert all("domain" in r for r in json.loads(cli("top", "--json")))
    assert all({"timestamp", "status"} <= set(r) for r in json.loads(cli("logs", "--limit", "3", "--json")))
    assert "this month" in cli("usage")


@pytest.mark.parametrize("name", mod.SELECTIONS)
def test_live_catalogs(cli, name):
    assert json.loads(cli(name, "catalog", "--json"))
