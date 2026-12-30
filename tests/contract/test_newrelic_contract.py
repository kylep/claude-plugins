import json

import pytest

from conftest import load_script, requires_env, run_cli

mod = load_script("newrelic")
pytestmark = [pytest.mark.contract, requires_env("NEW_RELIC_API_KEY")]

READS = [
    ["whoami"], ["nrql", "SELECT count(*) FROM Metric SINCE 1 hour ago"], ["event-types"],
    ["attributes", "Metric"], ["logs", "--limit", "1"], ["usage"], ["audit"], ["entities", "--limit", "1"],
    ["entities", "--count"], ["policies"], ["conditions"], ["issues"], ["muting-rules"], ["destinations"],
    ["channels"], ["workflows"], ["dashboards"], ["monitors"], ["monitor-results"], ["error-groups"],
    ["changes"], ["keys"],
]  # fmt: skip


@pytest.mark.parametrize("argv", READS, ids=lambda a: " ".join(a[:2]))
def test_live_read(argv, monkeypatch, capsys):
    """Every read command is accepted by the live schema and returns JSON."""
    run_cli(mod, argv + ["--json"], monkeypatch)
    json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("command", ["entity", "golden-metrics", "related", "service-levels"])
def test_live_entity_read(command, monkeypatch, capsys):
    run_cli(mod, ["entities", "--limit", "1", "--json"], monkeypatch)
    found = json.loads(capsys.readouterr().out)
    if not found:
        pytest.skip("no entities in this account")
    run_cli(mod, [command, found[0]["guid"], "--json"], monkeypatch)
    json.loads(capsys.readouterr().out)
