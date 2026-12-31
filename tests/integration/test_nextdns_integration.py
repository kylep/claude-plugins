import json

import pytest

from conftest import FakeResponse, http_error, load_script, patch_urlopen, run_cli

mod = load_script("nextdns")
pytestmark = pytest.mark.integration

API = "https://api.nextdns.io"
PROFILES = {"data": [{"id": "abc123", "name": "Home", "role": "owner"}, {"id": "def456", "name": "Kids", "role": "editor"}]}
EMPTY = FakeResponse(None, 204)


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("NEXTDNS_API_KEY", "TESTKEY")
    monkeypatch.setenv("NEXTDNS_PROFILE", "abc123")
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)


def rows(*data, cursor=None):
    return {"data": list(data), "meta": {"pagination": {"cursor": cursor}}}


# --- transport and errors ---------------------------------------------------


def test_request_shape(monkeypatch, capsys):
    fake = patch_urlopen(monkeypatch, mod, [PROFILES])
    run_cli(mod, ["profiles"], monkeypatch)
    assert fake.last_request.full_url == f"{API}/profiles"
    assert fake.last_request.get_header("X-api-key") == "TESTKEY"
    out = capsys.readouterr().out
    assert "abc123" in out and "Kids" in out


def test_missing_key(monkeypatch):
    monkeypatch.delenv("NEXTDNS_API_KEY")
    with pytest.raises(SystemExit, match="NEXTDNS_API_KEY"):
        run_cli(mod, ["profiles"], monkeypatch)


def test_http_error_shows_code_and_detail(monkeypatch):
    body = {"errors": [{"code": "maximum", "source": {"parameter": "limit"}, "detail": "too big"}]}
    patch_urlopen(monkeypatch, mod, [http_error(400, body)])
    with pytest.raises(SystemExit, match=r"HTTP 400: maximum \(limit\): too big"):
        run_cli(mod, ["top"], monkeypatch)


def test_errors_on_http_200_are_failures(monkeypatch):
    patch_urlopen(monkeypatch, mod, [{"errors": [{"code": "duplicate"}]}])
    with pytest.raises(SystemExit, match="duplicate"):
        run_cli(mod, ["allow", "add", "example.com"], monkeypatch)


def test_rate_limit_is_retried(monkeypatch, capsys):
    fake = patch_urlopen(monkeypatch, mod, [http_error(429, {"errors": [{"code": "rateLimit"}]}), PROFILES])
    run_cli(mod, ["profiles"], monkeypatch)
    assert len(fake.calls) == 2


# --- choosing a profile -----------------------------------------------------


def test_profile_by_name(monkeypatch):
    fake = patch_urlopen(monkeypatch, mod, [PROFILES, rows()])
    run_cli(mod, ["allow", "list", "--profile", "kids"], monkeypatch)
    assert fake.last_request.full_url == f"{API}/profiles/def456/allowlist"


def test_only_profile_is_used(monkeypatch):
    monkeypatch.delenv("NEXTDNS_PROFILE")
    fake = patch_urlopen(monkeypatch, mod, [{"data": PROFILES["data"][:1]}, rows()])
    run_cli(mod, ["deny", "list"], monkeypatch)
    assert fake.last_request.full_url == f"{API}/profiles/abc123/denylist"


def test_several_profiles_need_a_choice(monkeypatch):
    monkeypatch.delenv("NEXTDNS_PROFILE")
    patch_urlopen(monkeypatch, mod, [PROFILES])
    with pytest.raises(SystemExit, match="--profile.*Home.*Kids"):
        run_cli(mod, ["deny", "list"], monkeypatch)


# --- reading ----------------------------------------------------------------


def test_show_section_hides_token(monkeypatch, capsys):
    fake = patch_urlopen(monkeypatch, mod, [PROFILES, {"data": {"linkedIp": {"updateToken": "s3cret"}}}])
    run_cli(mod, ["show", "setup"], monkeypatch)
    assert fake.last_request.full_url == f"{API}/profiles/abc123/setup"
    out = capsys.readouterr().out
    assert "s3cret" not in out and "[hidden]" in out


def test_top_blocked(monkeypatch, capsys):
    fake = patch_urlopen(monkeypatch, mod, [PROFILES, rows({"domain": "ads.example.com", "queries": 7})])
    run_cli(mod, ["top", "--status", "blocked", "--from", "-7d", "--limit", "5"], monkeypatch)
    assert fake.last_request.full_url == f"{API}/profiles/abc123/analytics/domains?from=-7d&limit=5&status=blocked"
    assert "ads.example.com" in capsys.readouterr().out


def test_stats_destinations_send_a_type(monkeypatch):
    fake = patch_urlopen(monkeypatch, mod, [PROFILES, rows({"code": "US", "name": "United States", "queries": 2})])
    run_cli(mod, ["stats", "countries"], monkeypatch)
    assert "/analytics/destinations?" in fake.last_request.full_url and "type=countries" in fake.last_request.full_url


def test_device_filter_accepts_a_name(monkeypatch):
    devices = rows({"id": "D1", "name": "Tablet", "queries": 3}, {"id": "D2", "name": "pai", "queries": 1})
    fake = patch_urlopen(monkeypatch, mod, [PROFILES, devices, rows()])
    run_cli(mod, ["top", "--device", "PAI"], monkeypatch)
    assert "device=D2" in fake.last_request.full_url


def test_unknown_device(monkeypatch):
    patch_urlopen(monkeypatch, mod, [PROFILES, rows({"id": "D1", "name": "Tablet", "queries": 3})])
    with pytest.raises(SystemExit, match="No device.*Tablet"):
        run_cli(mod, ["logs", "--device", "nope"], monkeypatch)


def test_logs_show_why(monkeypatch, capsys):
    entry = {"timestamp": "2026-01-02T03:04:05.678Z", "domain": "ads.example.com", "status": "blocked",
             "device": {"id": "D1", "name": "Tablet"}, "reasons": [{"id": "denylist", "name": "Denylist"}]}
    fake = patch_urlopen(monkeypatch, mod, [PROFILES, rows(entry)])
    run_cli(mod, ["logs", "example", "--status", "blocked"], monkeypatch)
    assert "search=example" in fake.last_request.full_url and "status=blocked" in fake.last_request.full_url
    out = capsys.readouterr().out
    assert "Tablet" in out and "Denylist" in out and "2026-01-02 03:04:05" in out


def test_logs_follow_pages_up_to_the_limit(monkeypatch, capsys):
    page = [{"timestamp": "2026-01-02T03:04:05Z", "domain": f"d{i}.example", "status": "default"} for i in range(1000)]
    fake = patch_urlopen(monkeypatch, mod, [PROFILES, rows(*page, cursor="C1"), rows(*page[:500], cursor="C2")])
    run_cli(mod, ["logs", "--limit", "1200", "--json"], monkeypatch)
    assert "cursor=C1" in fake.last_request.full_url and len(fake.calls) == 3
    assert len(json.loads(capsys.readouterr().out)) == 1200


def test_small_log_limit_respects_the_api_minimum(monkeypatch, capsys):
    page = [{"timestamp": "2026-01-02T03:04:05Z", "domain": f"d{i}.example", "status": "default"} for i in range(10)]
    fake = patch_urlopen(monkeypatch, mod, [PROFILES, rows(*page)])
    run_cli(mod, ["logs", "--limit", "3", "--json"], monkeypatch)
    assert "limit=10" in fake.last_request.full_url
    assert len(json.loads(capsys.readouterr().out)) == 3


def test_usage_adds_up_every_profile(monkeypatch, capsys):
    def reply(req):
        if req.full_url.endswith("/profiles"):
            return PROFILES
        if ";series" in req.full_url:
            return rows({"status": "default", "queries": [0, 500, 500]})
        return rows({"status": "default", "queries": 900}, {"status": "blocked", "queries": 100})

    patch_urlopen(monkeypatch, mod, reply)
    run_cli(mod, ["usage"], monkeypatch)
    out = capsys.readouterr().out
    assert "2,000" in out  # both profiles, this month
    assert "720,000" in out  # 1,000 an hour over 30 days
    assert "over the free" in out
    assert "too short to rely on" in out


# --- writing ----------------------------------------------------------------


@pytest.mark.parametrize(
    "args,method,path,body",
    [
        (["allow", "add", "https://Example.com/x"], "POST", "allowlist", {"id": "example.com", "active": True}),
        (["deny", "pause", "example.com"], "PATCH", "denylist/example.com", {"active": False}),
        (["deny", "resume", "example.com"], "PATCH", "denylist/example.com", {"active": True}),
        (["allow", "remove", "example.com", "--yes"], "DELETE", "allowlist/example.com", None),
        (["blocklists", "add", "oisd"], "POST", "privacy/blocklists", {"id": "oisd"}),
        (["services", "add", "tiktok", "--recreation"], "POST", "parentalControl/services",
         {"id": "tiktok", "active": True, "recreation": True}),
        (["categories", "remove", "gambling", "--yes"], "DELETE", "parentalControl/categories/gambling", None),
        (["set", "security", "nrd=true"], "PATCH", "security", {"nrd": True}),
        (["set", "settings/logs", "drop.ip=true", "retention=604800"], "PATCH", "settings/logs",
         {"drop": {"ip": True}, "retention": 604800}),
        (["rewrites", "add", "nas.example.com", "192.0.2.10"], "POST", "rewrites",
         {"name": "nas.example.com", "content": "192.0.2.10"}),
        (["rewrites", "remove", "rw1", "--yes"], "DELETE", "rewrites/rw1", None),
        (["clear-logs", "--yes"], "DELETE", "logs", None),
    ],
)
def test_writes(monkeypatch, args, method, path, body):
    fake = patch_urlopen(monkeypatch, mod, [PROFILES, EMPTY])
    run_cli(mod, args, monkeypatch)
    assert fake.last_request.get_method() == method
    assert fake.last_request.full_url == f"{API}/profiles/abc123/{path}"
    assert fake.request_body() == body


@pytest.mark.parametrize(
    "args",
    [["allow", "remove", "example.com"], ["clear-logs"], ["blocklists", "remove", "oisd"], ["rewrites", "remove", "rw1"],
     ["api", "DELETE", "/profiles/abc123", "--write"]],
)
def test_deletes_need_yes(monkeypatch, args):
    fake = patch_urlopen(monkeypatch, mod, [PROFILES])
    with pytest.raises(SystemExit, match="--yes"):
        run_cli(mod, args, monkeypatch)
    assert all(c.get_method() == "GET" for c in fake.calls)


@pytest.mark.parametrize(
    "args", [["deny", "add", "example.com"], ["clear-logs"], ["set", "security", "nrd=true"],
             ["api", "PATCH", "/profiles/abc123", "--data", "{}"]],
)
def test_dry_run_sends_nothing(monkeypatch, capsys, args):
    fake = patch_urlopen(monkeypatch, mod, [PROFILES])
    run_cli(mod, [*args, "--dry-run"], monkeypatch)
    assert all(c.get_method() == "GET" for c in fake.calls)
    assert "Dry run" in capsys.readouterr().out


def test_set_refuses_whole_lists(monkeypatch):
    fake = patch_urlopen(monkeypatch, mod, [PROFILES])
    with pytest.raises(SystemExit, match="replaces the whole list"):
        run_cli(mod, ["set", "privacy", 'blocklists=[{"id":"oisd"}]'], monkeypatch)
    assert all(c.get_method() == "GET" for c in fake.calls)


def test_catalog(monkeypatch, capsys):
    fake = patch_urlopen(monkeypatch, mod, [{"data": [{"id": "tiktok", "name": "TikTok"}, {"id": "roblox"}]}])
    run_cli(mod, ["services", "catalog", "tik"], monkeypatch)
    assert fake.last_request.full_url == f"{API}/parentalControl/services"
    out = capsys.readouterr().out
    assert "tiktok" in out and "roblox" not in out


# --- everything else --------------------------------------------------------


def test_api_get_redacts(monkeypatch, capsys):
    fake = patch_urlopen(monkeypatch, mod, [{"data": {"updateToken": "s3cret"}}])
    run_cli(mod, ["api", "GET", "/profiles/abc123/setup/linkedIp"], monkeypatch)
    assert fake.last_request.full_url == f"{API}/profiles/abc123/setup/linkedIp"
    assert "s3cret" not in capsys.readouterr().out


def test_api_write_needs_a_flag(monkeypatch):
    fake = patch_urlopen(monkeypatch, mod, [])
    with pytest.raises(SystemExit, match="--write"):
        run_cli(mod, ["api", "PATCH", "/profiles/abc123", "--data", "{}"], monkeypatch)
    assert not fake.calls


@pytest.mark.parametrize("path", ["https://evil.example/x", "//evil.example/x", "profiles", "@evil.example/"])
def test_api_only_talks_to_nextdns(monkeypatch, path):
    fake = patch_urlopen(monkeypatch, mod, [])
    with pytest.raises(SystemExit, match="start with"):
        run_cli(mod, ["api", "GET", path], monkeypatch)
    assert not fake.calls
