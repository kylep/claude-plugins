import json
import re

import pytest

from conftest import http_error, load_script, patch_urlopen, run_cli

mod = load_script("newrelic")
pytestmark = pytest.mark.integration

KEY = "NRAK-TEST"


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("NEW_RELIC_API_KEY", KEY)
    monkeypatch.setenv("NEW_RELIC_ACCOUNT_ID", "42")
    monkeypatch.delenv("NEW_RELIC_REGION", raising=False)
    monkeypatch.delenv("NEW_RELIC_LICENSE_KEY", raising=False)
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)


def account(**body):
    return {"data": {"actor": {"account": body}}}


def actor(**body):
    return {"data": {"actor": body}}


def nrql(rows, **extra):
    return account(nrql={"results": rows, "metadata": {"messages": []}, "queryProgress": None, **extra})


# ---------------------------------------------------------------------------
# Transport and errors
# ---------------------------------------------------------------------------


def test_request_shape(monkeypatch, capsys):
    fake = patch_urlopen(monkeypatch, mod, [nrql([{"count": 3}])])
    run_cli(mod, ["nrql", "SELECT count(*) FROM Log"], monkeypatch)
    req = fake.last_request
    assert req.full_url == "https://api.newrelic.com/graphql"
    assert req.get_header("Api-key") == KEY
    assert fake.request_body()["variables"]["nrql"] == "SELECT count(*) FROM Log"
    assert "count\n3" in capsys.readouterr().out


def test_region_selects_host(monkeypatch):
    monkeypatch.setenv("NEW_RELIC_REGION", "eu")
    fake = patch_urlopen(monkeypatch, mod, [nrql([])])
    run_cli(mod, ["nrql", "x"], monkeypatch)
    assert fake.last_request.full_url == "https://api.eu.newrelic.com/graphql"


def test_missing_key(monkeypatch):
    monkeypatch.delenv("NEW_RELIC_API_KEY")
    with pytest.raises(SystemExit, match="NEW_RELIC_API_KEY"):
        run_cli(mod, ["whoami"], monkeypatch)


def test_graphql_errors_on_http_200_exit(monkeypatch):
    err = {"message": "Access denied.", "path": ["actor", "account"], "extensions": {"errorClass": "ACCESS_DENIED"}}
    patch_urlopen(monkeypatch, mod, [{"data": None, "errors": [err]}])
    with pytest.raises(SystemExit, match=r"\[ACCESS_DENIED\] Access denied. \(at actor.account\)"):
        run_cli(mod, ["policies"], monkeypatch)


def test_retries_429(monkeypatch, capsys):
    fake = patch_urlopen(monkeypatch, mod, [http_error(429, {}), nrql([{"count": 1}])])
    run_cli(mod, ["nrql", "x"], monkeypatch)
    assert len(fake.calls) == 2


def test_5xx_retries_reads_but_never_writes(monkeypatch):
    fake = patch_urlopen(monkeypatch, mod, lambda req: http_error(502, {}))
    with pytest.raises(SystemExit, match="502"):
        run_cli(mod, ["nrql", "x"], monkeypatch)
    assert len(fake.calls) == mod.MAX_ATTEMPTS
    fake = patch_urlopen(monkeypatch, mod, lambda req: http_error(502, {}))
    with pytest.raises(SystemExit, match="502"):
        run_cli(mod, ["create-policy", "--name", "p"], monkeypatch)
    assert len(fake.calls) == 1


# ---------------------------------------------------------------------------
# Account selection
# ---------------------------------------------------------------------------


def accounts(*ids, storage=None):
    return actor(accounts=[{"id": i, "name": f"A{i}"} for i in ids], organization={"storageAccountId": storage})


def test_account_auto_detect_skips_storage_account(monkeypatch):
    monkeypatch.delenv("NEW_RELIC_ACCOUNT_ID")
    fake = patch_urlopen(monkeypatch, mod, [accounts(1, 2, storage=2), nrql([])])
    run_cli(mod, ["nrql", "x"], monkeypatch)
    assert fake.request_body()["variables"]["account"] == 1


def test_account_ambiguous_lists_choices(monkeypatch):
    monkeypatch.delenv("NEW_RELIC_ACCOUNT_ID")
    patch_urlopen(monkeypatch, mod, [accounts(1, 3)])
    with pytest.raises(SystemExit, match="(?s)--account.*1  A1.*3  A3"):
        run_cli(mod, ["nrql", "x"], monkeypatch)


def test_account_flag_beats_env(monkeypatch):
    fake = patch_urlopen(monkeypatch, mod, [nrql([])])
    run_cli(mod, ["nrql", "x", "--account", "7"], monkeypatch)
    assert fake.request_body()["variables"]["account"] == 7


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------


def test_nrql_async_polls_until_complete(monkeypatch, capsys):
    pending = nrql(None, queryProgress={"queryId": "q1", "completed": False, "retryAfter": 1})
    done = account(nrqlQueryProgress={"results": [{"count": 9}], "queryProgress": {"completed": True}})
    fake = patch_urlopen(monkeypatch, mod, [pending, done])
    run_cli(mod, ["nrql", "x", "--async"], monkeypatch)
    assert fake.request_body()["variables"]["id"] == "q1"
    assert "9" in capsys.readouterr().out


def test_nrql_csv(monkeypatch, capsys):
    patch_urlopen(monkeypatch, mod, [nrql([{"a": 1, "b": ["x"]}, {"a": 2}])])
    run_cli(mod, ["nrql", "x", "--csv"], monkeypatch)
    assert capsys.readouterr().out.splitlines() == ["a,b", '1,"[""x""]"', "2,"]


def test_policies_omits_absent_name_filter(monkeypatch):
    """A null nameLike makes New Relic return no policies at all."""
    found = account(alerts={"policiesSearch": {"policies": [], "nextCursor": None}})
    fake = patch_urlopen(monkeypatch, mod, [found, found])
    run_cli(mod, ["policies"], monkeypatch)
    assert fake.request_body()["variables"]["criteria"] == {}
    run_cli(mod, ["policies", "--name", "x"], monkeypatch)
    assert fake.request_body()["variables"]["criteria"] == {"nameLike": "x"}


def test_entities_builds_query_and_pages(monkeypatch, capsys):
    def page(name, cursor):
        entity = {"name": name, "guid": "G", "domain": "APM", "type": "APPLICATION", "reporting": True}
        return actor(entitySearch={"results": {"entities": [entity], "nextCursor": cursor}})

    fake = patch_urlopen(monkeypatch, mod, [page("one", "c"), page("two", None)])
    args = ["entities", "--name", "o'b", "--domain", "apm", "--tag", "team=x", "--not-reporting"]
    run_cli(mod, args, monkeypatch)
    assert fake.request_body(0)["variables"]["q"] == (
        r"name LIKE 'o\'b' AND domain = 'APM' AND reporting = 'false' AND tags.`team` = 'x'"
    )
    assert fake.request_body(1)["variables"]["cursor"] == "c"
    out = capsys.readouterr().out
    assert "one" in out and "two" in out


def test_golden_metrics_strips_timeseries(monkeypatch, capsys):
    metric = {"name": "t", "title": "Throughput", "unit": "COUNT", "query": "SELECT x FROM M SINCE 1 hour ago TIMESERIES AUTO"}
    entity = actor(entity={"accountId": 5, "goldenMetrics": {"metrics": [metric]}})
    fake = patch_urlopen(monkeypatch, mod, [entity, nrql([{"x": 12.5}])])
    run_cli(mod, ["golden-metrics", "G"], monkeypatch)
    assert fake.request_body(0)["variables"]["since"] == "30 minutes ago"
    assert fake.request_body(1)["variables"]["nrql"] == "SELECT x FROM M SINCE 1 hour ago"
    assert fake.request_body(1)["variables"]["account"] == 5
    assert "Throughput  12.5" in capsys.readouterr().out


def test_trace_prints_tree_and_survives_orphans(monkeypatch, capsys):
    def span(i, parent, ts):
        return {"id": i, "parentId": parent, "name": i, "durationMs": 1, "timestamp": ts}

    trace = {"id": "T", "timestamp": 0, "durationMs": 5, "entities": [{"name": "svc"}],
             "spans": [span("child", "root", 2), span("root", None, 1), span("orphan", "gone", 3)]}  # fmt: skip
    patch_urlopen(monkeypatch, mod, [actor(distributedTracing={"trace": trace})])
    run_cli(mod, ["trace", "T"], monkeypatch)
    out = capsys.readouterr().out
    assert "\n- root" in out and "\n  - child" in out and "\n- orphan" in out


def test_keys_never_requests_the_full_key(monkeypatch, capsys):
    found = actor(apiAccess={"keySearch": {"nextCursor": None, "keys": [
        {"id": "1", "name": "k", "type": "USER", "obfuscatedKey": "NRAK-A..."}]}})  # fmt: skip
    fake = patch_urlopen(monkeypatch, mod, [found])
    run_cli(mod, ["keys"], monkeypatch)
    assert not re.search(r"\bkey\b", fake.request_body()["query"])


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------

DASH = {"name": "D", "pages": [{"guid": "PG", "name": "P", "widgets": [{"id": "1", "rawConfiguration": {}}]}]}

WRITES = {
    "tag": ["tag", "G", "team=a", "team=b", "env=prod"],
    "untag": ["untag", "G", "team"],
    "create-policy": ["create-policy", "--name", "p"],
    "update-policy": ["update-policy", "1", "--name", "p"],
    "static": ["create-condition", "--policy", "1", "--name", "c", "--query", "SELECT count(*) FROM Log",
               "--critical", "5", "--warning", "3", "--fill", "0",
               "--signal-lost-after", "600", "--signal-lost-action", "open"],
    "baseline": ["create-condition", "--policy", "1", "--name", "c", "--query", "SELECT count(*) FROM Log",
                 "--critical", "3", "--baseline", "UPPER_ONLY", "--method", "EVENT_TIMER"],
    "ack-issue": ["ack-issue", "i"],
    "unack-issue": ["unack-issue", "i"],
    "resolve-issue": ["resolve-issue", "i"],
    "create-muting-rule": ["create-muting-rule", "--name", "m", "--match", "policyId EQUALS 1",
                           "--match", "conditionName IN a b, c", "--match", "targetName IS_NOT_BLANK",
                           "--start", "2026-01-31T22:00", "--end", "2026-01-31T23:00"],
    "email-destination": ["create-destination", "--type", "EMAIL", "--name", "d", "--target", "a@b.c"],
    "webhook-destination": ["create-destination", "--type", "WEBHOOK", "--name", "d", "--target", "https://x"],
    "email-channel": ["create-channel", "--type", "EMAIL", "--name", "c", "--destination", "1"],
    "webhook-channel": ["create-channel", "--type", "WEBHOOK", "--name", "c", "--destination", "1"],
    "create-workflow": ["create-workflow", "--name", "w", "--channel", "1", "--policy", "2", "--priority", "CRITICAL"],
    "create-dashboard": ["create-dashboard", "--file", "DASH"],
    "update-dashboard": ["update-dashboard", "G", "--file", "DASH"],
    "undelete-dashboard": ["undelete-dashboard", "G"],
    "ping": ["create-monitor", "--name", "m", "--url", "https://x", "--location", "US_EAST_1", "--expect-text", "ok"],
    "browser": ["create-monitor", "--name", "m", "--url", "https://x", "--location", "US_EAST_1", "--browser"],
    "set-error-group": ["set-error-group", "e", "RESOLVED"],
    "deployment": ["create-change", "G", "--version", "1.2", "--commit", "abc", "--user", "me"],
    "custom-change": ["create-change", "G", "--category", "Mine", "--type", "Other", "--custom"],
    **{name: [name, "X"] for name in mod.DELETES},
}  # fmt: skip


def dry_run(name, monkeypatch, capsys, tmp_path):
    path = tmp_path / "dash.json"
    path.write_text(json.dumps(DASH))
    argv = [str(path) if a == "DASH" else a for a in WRITES[name]]
    fake = patch_urlopen(monkeypatch, mod, [])
    with pytest.raises(SystemExit) as stop:
        run_cli(mod, argv + ["--dry-run"], monkeypatch)
    assert stop.value.code == 0 and fake.calls == []
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("name", WRITES)
def test_dry_run_prints_a_mutation_and_sends_nothing(name, monkeypatch, capsys, tmp_path):
    assert mod.is_mutation(dry_run(name, monkeypatch, capsys, tmp_path)["query"])


def test_condition_payload(monkeypatch, capsys, tmp_path):
    condition = dry_run("static", monkeypatch, capsys, tmp_path)["variables"]["condition"]
    assert [t["priority"] for t in condition["terms"]] == ["CRITICAL", "WARNING"]
    assert condition["signal"] == {
        "aggregationWindow": 60, "aggregationMethod": "EVENT_FLOW", "aggregationDelay": 120,
        "fillOption": "STATIC", "fillValue": 0.0,
    }  # fmt: skip
    assert condition["expiration"]["openViolationOnExpiration"] is True
    signal = dry_run("baseline", monkeypatch, capsys, tmp_path)["variables"]["condition"]["signal"]
    assert "aggregationTimer" in signal and "aggregationDelay" not in signal


def test_muting_rule_match_parsing(monkeypatch, capsys, tmp_path):
    rule = dry_run("create-muting-rule", monkeypatch, capsys, tmp_path)["variables"]["rule"]
    assert [c["values"] for c in rule["condition"]["conditions"]] == [["1"], ["a b", "c"], []]


def test_create_dashboard_drops_ids_but_update_keeps_them(monkeypatch, capsys, tmp_path):
    created = dry_run("create-dashboard", monkeypatch, capsys, tmp_path)["variables"]["dashboard"]
    updated = dry_run("update-dashboard", monkeypatch, capsys, tmp_path)["variables"]["dashboard"]
    assert "guid" not in created["pages"][0] and updated["pages"][0]["guid"] == "PG"


def test_update_condition_sends_only_what_was_passed(monkeypatch, capsys):
    current = account(alerts={"nrqlCondition": {"type": "BASELINE"}})
    done = {"data": {"alertsNrqlConditionBaselineUpdate": {"id": "1", "name": "c", "enabled": False}}}
    fake = patch_urlopen(monkeypatch, mod, [current, done])
    run_cli(mod, ["update-condition", "1", "--disable"], monkeypatch)
    assert fake.request_body()["variables"]["condition"] == {"enabled": False}


def test_update_condition_threshold_needs_the_whole_term(monkeypatch):
    patch_urlopen(monkeypatch, mod, [])
    with pytest.raises(SystemExit, match="--operator, --duration, --occurrences"):
        run_cli(mod, ["update-condition", "1", "--critical", "5"], monkeypatch)


@pytest.mark.parametrize(
    "payload",
    [{"errors": [{"description": "no", "type": "X"}]}, {"error": {"description": "no"}}],
)
def test_errors_inside_a_mutation_payload_are_failures(payload, monkeypatch):
    patch_urlopen(monkeypatch, mod, [{"data": {"dashboardDelete": payload}}])
    with pytest.raises(SystemExit, match="rejected.*no"):
        run_cli(mod, ["delete-dashboard", "G", "--yes"], monkeypatch)


def test_delete_requires_yes(monkeypatch):
    fake = patch_urlopen(monkeypatch, mod, [])
    with pytest.raises(SystemExit, match="--yes"):
        run_cli(mod, ["delete-policy", "1"], monkeypatch)
    assert fake.calls == []


def test_workflow_without_filter_is_refused(monkeypatch):
    with pytest.raises(SystemExit, match="--all-issues"):
        run_cli(mod, ["create-workflow", "--name", "w", "--channel", "1"], monkeypatch)


def test_deployment_needs_version(monkeypatch):
    with pytest.raises(SystemExit, match="--version"):
        run_cli(mod, ["create-change", "G"], monkeypatch)


def test_set_monitor_uses_the_mutation_for_its_type(monkeypatch, capsys):
    found = actor(entity={"name": "m", "monitorType": "SCRIPT_API"})
    fake = patch_urlopen(monkeypatch, mod, [found, {"data": {"syntheticsUpdateScriptApiMonitor": {"errors": []}}}])
    run_cli(mod, ["set-monitor", "G", "DISABLED"], monkeypatch)
    assert "SyntheticsUpdateScriptApiMonitorInput!" in fake.request_body()["query"]


# ---------------------------------------------------------------------------
# Ingest and escape hatches
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv,url",
    [
        (["send-event", "Test", "--attr", "n=5"], "https://insights-collector.newrelic.com/v1/accounts/42/events"),
        (["send-metric", "m", "1.5"], "https://metric-api.newrelic.com/metric/v1"),
        (["send-log", "hi", "--level", "info"], "https://log-api.newrelic.com/log/v1"),
    ],
)
def test_ingest_uses_license_key(argv, url, monkeypatch, capsys):
    monkeypatch.setenv("NEW_RELIC_LICENSE_KEY", "lic")
    fake = patch_urlopen(monkeypatch, mod, [{"requestId": "r1"}])
    run_cli(mod, argv, monkeypatch)
    assert fake.last_request.full_url == url
    assert fake.last_request.get_header("Api-key") == "lic"
    assert "r1" in capsys.readouterr().out


def test_ingest_refuses_without_license_key(monkeypatch):
    fake = patch_urlopen(monkeypatch, mod, [])
    with pytest.raises(SystemExit, match="NEW_RELIC_LICENSE_KEY"):
        run_cli(mod, ["send-log", "hi"], monkeypatch)
    assert fake.calls == []


def test_gql_mutation_needs_write(monkeypatch, capsys):
    fake = patch_urlopen(monkeypatch, mod, [{"data": {}}])
    with pytest.raises(SystemExit, match="--write"):
        run_cli(mod, ["gql", "mutation { x }"], monkeypatch)
    assert fake.calls == []
    run_cli(mod, ["gql", "mutation { x }", "--write"], monkeypatch)
    assert len(fake.calls) == 1


def test_gql_dry_run_sends_nothing(monkeypatch, capsys):
    fake = patch_urlopen(monkeypatch, mod, [])
    run_cli(mod, ["gql", "mutation { x }", "--write", "--dry-run"], monkeypatch)
    assert fake.calls == [] and json.loads(capsys.readouterr().out)["query"] == "mutation { x }"


def test_gql_prints_partial_data_and_fails(monkeypatch, capsys):
    patch_urlopen(monkeypatch, mod, [{"data": {"a": 1}, "errors": [{"message": "m"}]}])
    with pytest.raises(SystemExit) as stop:
        run_cli(mod, ["gql", "{ a b }"], monkeypatch)
    assert stop.value.code == 1 and '"a": 1' in capsys.readouterr().out
