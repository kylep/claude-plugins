#!/usr/bin/env python3
"""NextDNS CLI: usage, logs, analytics, allow and deny lists, and settings.

Wraps the NextDNS API (https://docs.nextdns.io/api-reference/quickstart).
Standard library only.

Setup:
  export NEXTDNS_API_KEY="..."     # bottom of https://my.nextdns.io/account
  export NEXTDNS_PROFILE="abc123"  # optional; needed only with several profiles

Run with --help for the commands, or <command> --help for its options.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

API = "https://api.nextdns.io"
FREE_MONTHLY_QUERIES = 300_000

# Command name -> (analytics path, fixed parameters)
BREAKDOWNS = {
    "status": ("status", {}),
    "reasons": ("reasons", {}),
    "devices": ("devices", {}),
    "ips": ("ips", {}),
    "protocols": ("protocols", {}),
    "ip-versions": ("ipVersions", {}),
    "encryption": ("encryption", {}),
    "query-types": ("queryTypes", {}),
    "dnssec": ("dnssec", {}),
    "countries": ("destinations", {"type": "countries"}),
    "companies": ("destinations", {"type": "gafam"}),
}
# Things picked from a NextDNS catalog. Command name -> API path
SELECTIONS = {
    "blocklists": "privacy/blocklists",
    "natives": "privacy/natives",
    "services": "parentalControl/services",
    "categories": "parentalControl/categories",
}
DOMAIN_LISTS = {"allow": "allowlist", "deny": "denylist"}
STATUSES = ("default", "blocked", "allowed", "error", "rewritten", "relayed")


# --- API --------------------------------------------------------------------


def api_key() -> str:
    key = os.environ.get("NEXTDNS_API_KEY")
    if not key:
        sys.exit("NEXTDNS_API_KEY is not set. Get a key at the bottom of https://my.nextdns.io/account")
    return key


def describe_errors(errors: list[dict]) -> str:
    out = []
    for e in errors:
        source = e.get("source") or {}
        where = source.get("parameter") or source.get("pointer")
        out.append(e.get("code", "error") + (f" ({where})" if where else "") + (f": {e['detail']}" if e.get("detail") else ""))
    return "; ".join(out)


def call(method: str, path: str, params: dict | None = None, body: Any = None) -> Any:
    url = API + path + (f"?{urlencode(params)}" if params else "")
    headers = {"X-Api-Key": api_key(), "User-Agent": "pai-tools-nextdns"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    for attempt in range(4):
        try:
            with urlopen(Request(url, data=data, method=method, headers=headers), timeout=30) as resp:
                raw = resp.read()
            break
        except HTTPError as e:
            if e.code == 429 and attempt < 3:
                time.sleep(5 * 2**attempt)
                continue
            text = e.read().decode(errors="replace")
            try:
                text = describe_errors(json.loads(text)["errors"])
            except (ValueError, KeyError, TypeError, AttributeError):
                text = text[:300]
            sys.exit(f"NextDNS API error, HTTP {e.code}: {text}")
        except URLError as e:
            sys.exit(f"Could not reach the NextDNS API: {e.reason}")
    if not raw:
        return {}
    result = json.loads(raw)
    # A declined change comes back as 200 OK with an errors array.
    if isinstance(result, dict) and result.get("errors"):
        sys.exit(f"NextDNS declined: {describe_errors(result['errors'])}")
    return result


def fetch(path: str, params: dict, limit: int, page_max: int = 1000, page_min: int = 1) -> list[dict]:
    """Follow pages until `limit` rows are in hand."""
    rows: list[dict] = []
    params = dict(params)
    while len(rows) < limit:
        params["limit"] = max(page_min, min(page_max, limit - len(rows)))
        page = call("GET", path, dict(sorted(params.items())))
        rows += page["data"]
        cursor = ((page.get("meta") or {}).get("pagination") or {}).get("cursor")
        if not cursor or not page["data"]:
            break
        params["cursor"] = cursor
    return rows[:limit]


def profile_path(args: argparse.Namespace) -> str:
    """Resolve --profile / NEXTDNS_PROFILE (an ID or a name) to its API path."""
    wanted = args.profile or os.environ.get("NEXTDNS_PROFILE")
    profiles = call("GET", "/profiles")["data"]
    if wanted:
        matches = [p for p in profiles if p["id"] == wanted] or [
            p for p in profiles if (p.get("name") or "").lower() == wanted.lower()
        ]
    else:
        matches = profiles
    if len(matches) != 1:
        known = ", ".join(f"{p['id']} ({p.get('name') or 'unnamed'})" for p in profiles) or "none"
        problem = f"No single profile matches '{wanted}'" if wanted else "Choose a profile"
        sys.exit(f"{problem}: pass --profile or set NEXTDNS_PROFILE. Available: {known}")
    return f"/profiles/{quote(matches[0]['id'], safe='')}"


def device_id(base: str, wanted: str) -> str:
    """Accept a device ID or name; the API takes IDs only."""
    devices = fetch(f"{base}/analytics/devices", {}, 1000)
    for d in devices:
        if d["id"] == wanted:
            return wanted
    named = [d for d in devices if (d.get("name") or "").lower() == wanted.lower()]
    if len(named) != 1:
        known = ", ".join(f"{d['id']} ({d.get('name') or 'unnamed'})" for d in devices) or "none"
        sys.exit(f"{'No device' if not named else 'Several devices'} called '{wanted}'. Available: {known}")
    return named[0]["id"]


# --- values -----------------------------------------------------------------


def clean_domain(value: str) -> str:
    """The form the API wants, from a pasted URL, wildcard or Unicode name."""
    host = re.sub(r"^[a-z][a-z0-9+.-]*://", "", value.strip().lower())
    host = re.split(r"[/?#]", host)[0]
    host = re.sub(r":\d+$", "", host).removeprefix("*.").strip(".")
    try:
        host = ".".join(label if label.isascii() else label.encode("idna").decode() for label in host.split("."))
    except UnicodeError:
        host = ""
    if not re.fullmatch(r"[a-z0-9_-]{1,63}(\.[a-z0-9_-]{1,63})*", host):
        sys.exit(f"'{value}' is not a domain")
    return host


def parse_value(text: str) -> Any:
    words = {"true": True, "on": True, "false": False, "off": False, "null": None, "none": None}
    if text.lower() in words:
        return words[text.lower()]
    try:
        return json.loads(text)
    except ValueError:
        return text


def nest(pairs: list[str]) -> dict:
    """['drop.ip=true'] -> {'drop': {'ip': True}}"""
    out: dict = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or not key:
            sys.exit(f"Expected key=value, got '{pair}'")
        *parents, last = key.split(".")
        node = out
        for p in parents:
            node = node.setdefault(p, {})
        node[last] = parse_value(value)
    return out


def redact(data: Any) -> Any:
    """Hide the linked-IP token: anyone holding it can repoint the profile."""
    data = copy.deepcopy(data)

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if k == "updateToken" and v:
                    node[k] = "[hidden]"
                else:
                    walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(data)
    return data


def hourly_rate(series: list[dict]) -> tuple[int, int, float]:
    """(queries, hours, queries per hour), counting from the first active hour,
    so a profile that started recently is not averaged over empty days."""
    hours = [sum(h) for h in zip(*(s["queries"] for s in series))]
    first = next((i for i, n in enumerate(hours) if n), len(hours))
    active = hours[first:]
    return sum(active), len(active), sum(active) / len(active) if active else 0.0


# --- output -----------------------------------------------------------------


def dump(data: Any) -> None:
    print(json.dumps(redact(data), indent=2, ensure_ascii=False))


def table(rows: list[list[Any]]) -> None:
    if not rows:
        print("Nothing found.")
        return
    cells = [["" if c is None else str(c) for c in r] for r in rows]
    widths = [max(len(r[i]) for r in cells) for i in range(len(cells[0]))]
    for r in cells:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip())


def row_label(row: dict) -> list[str]:
    """Describe an analytics row, whichever breakdown it came from."""
    fields = [k for k in row if k not in ("queries", "domains", "geo", "network", "root", "tracker")]
    label = " ".join(str(row[k]) for k in fields)
    geo, network = row.get("geo") or {}, row.get("network") or {}
    extra = [geo.get("city"), geo.get("country"), network.get("isp")]
    return [label, ", ".join(x for x in extra if x)]


def write(args: argparse.Namespace, method: str, path: str, body: Any, done: str) -> None:
    if args.dry_run:
        print(f"Dry run, nothing sent: {method} {API}{path}")
        if body is not None:
            dump(body)
        return
    if method == "DELETE" and not args.yes:
        sys.exit(f"This deletes something: {method} {path}\nCheck with the user, then add --yes.")
    result = call(method, path, body=body)
    if result.get("data"):
        dump(result["data"])
    print(done)


# --- commands ---------------------------------------------------------------


def cmd_profiles(args: argparse.Namespace) -> None:
    data = call("GET", "/profiles")["data"]
    dump(data) if args.json else table([[p["id"], p.get("name") or "(unnamed)", p["role"]] for p in data])


def cmd_show(args: argparse.Namespace) -> None:
    section = "/" + args.section.strip("/") if args.section else ""
    dump(call("GET", profile_path(args) + section)["data"])


def cmd_usage(args: argparse.Namespace) -> None:
    now = datetime.now(timezone.utc)
    month = now.strftime("%Y-%m-01T00:00:00Z")
    total, rate, rows = 0, 0.0, []
    for p in call("GET", "/profiles")["data"]:
        base = f"/profiles/{quote(p['id'], safe='')}/analytics/status"
        used = sum(r["queries"] for r in fetch(base, {"from": month}, 1000))
        recent = call("GET", base + ";series", {"from": "-7d", "interval": "1h"})["data"]
        _, hours, per_hour = hourly_rate(recent)
        total += used
        rate += per_hour
        rows.append({"id": p["id"], "name": p.get("name"), "month": used, "hours_sampled": hours,
                     "per_30_days": round(per_hour * 720)})
    projected = round(rate * 720)
    if args.json:
        dump({"profiles": rows, "month": total, "per_30_days": projected, "free_limit": FREE_MONTHLY_QUERIES})
        return
    for r in rows:
        print(f"{r['name'] or r['id']}: {r['month']:,} queries this month (UTC); "
              f"about {r['per_30_days']:,} per 30 days, from {r['hours_sampled']} h of recent traffic"
              + (" (too short to rely on)" if r["hours_sampled"] < 24 else ""))
    print(f"All profiles: {total:,} so far, about {projected:,} per 30 days: "
          f"{'over' if projected > FREE_MONTHLY_QUERIES else 'under'} the free plan's {FREE_MONTHLY_QUERIES:,}. "
          "Counts only queries that were logged.")


def time_and_device(args: argparse.Namespace, base: str) -> dict:
    params = {"from": args.since, "to": args.until}
    if args.device:
        params["device"] = device_id(base, args.device)
    return {k: v for k, v in params.items() if v}


def cmd_top(args: argparse.Namespace) -> None:
    base = profile_path(args)
    params = time_and_device(args, base)
    if args.status:
        params["status"] = args.status
    if args.reason:
        params["reason"] = args.reason
    if args.root:
        params["root"] = "true"
    data = fetch(f"{base}/analytics/domains", params, args.limit)
    dump(data) if args.json else table([[f"{r['queries']:,}", r["domain"], r.get("tracker")] for r in data])


def cmd_stats(args: argparse.Namespace) -> None:
    base = profile_path(args)
    path, fixed = BREAKDOWNS[args.breakdown]
    params = {**time_and_device(args, base), **fixed}
    if args.interval:
        params.setdefault("from", "-1d")
        params["interval"] = args.interval
        dump(call("GET", f"{base}/analytics/{path};series", {**params, "limit": args.limit}))
        return
    data = fetch(f"{base}/analytics/{path}", params, args.limit)
    dump(data) if args.json else table([[f"{r['queries']:,}", *row_label(r)] for r in data])


def cmd_logs(args: argparse.Namespace) -> None:
    base = profile_path(args)
    params = time_and_device(args, base)
    if args.search:
        params["search"] = args.search.lower()
    if args.status:
        params["status"] = args.status
    if args.raw:
        params["raw"] = "1"
    data = fetch(f"{base}/logs", params, args.limit, page_min=10)
    if args.json:
        dump(data)
        return
    table([
        [
            r["timestamp"][:19].replace("T", " "),
            r["status"],
            (r.get("device") or {}).get("name") or (r.get("device") or {}).get("id") or "-",
            r.get("domain") or "(not logged)",
            ", ".join(x.get("name") or x["id"] for x in r.get("reasons") or []),
        ]
        for r in data
    ])


def cmd_domain_list(args: argparse.Namespace) -> None:
    name = DOMAIN_LISTS[args.command]
    if args.action != "list" and not args.domain:
        sys.exit(f"Which domain? Usage: {args.command} {args.action} DOMAIN")
    domain = clean_domain(args.domain) if args.domain else None
    base = f"{profile_path(args)}/{name}"
    if args.action == "list":
        data = call("GET", base)["data"]
        dump(data) if args.json else table([[r["id"], "" if r["active"] else "paused"] for r in data])
    elif args.action == "add":
        write(args, "POST", base, {"id": domain, "active": True}, f"Added {domain} to the {name}.")
    elif args.action == "remove":
        write(args, "DELETE", f"{base}/{quote(domain, safe='')}", None, f"Removed {domain} from the {name}.")
    else:
        write(args, "PATCH", f"{base}/{quote(domain, safe='')}", {"active": args.action == "resume"},
              f"{args.action.capitalize()}d {domain} on the {name}.")


def cmd_selection(args: argparse.Namespace) -> None:
    path = SELECTIONS[args.command]
    if args.action in ("list", "catalog"):
        base = "" if args.action == "catalog" else profile_path(args)
        data = call("GET", f"{base}/{path}")["data"]
        if args.item:
            data = [r for r in data if args.item.lower() in json.dumps(r, ensure_ascii=False).lower()]
        if args.json:
            dump(data)
            return
        table([[r["id"], "paused" if r.get("active") is False else "", "off in recreation time" if r.get("recreation") else "",
                (r.get("description") or "")[:90]] for r in data])
        return
    if not args.item:
        sys.exit(f"Which one? See: {args.command} catalog")
    base = f"{profile_path(args)}/{path}"
    if args.action == "add":
        body: dict = {"id": args.item}
        if path.startswith("parentalControl"):
            body |= {"active": True, "recreation": args.recreation}
        write(args, "POST", base, body, f"Added {args.item} to {args.command}.")
    else:
        write(args, "DELETE", f"{base}/{quote(args.item, safe='')}", None, f"Removed {args.item} from {args.command}.")


def cmd_set(args: argparse.Namespace) -> None:
    section = args.section.strip("/")
    if not re.fullmatch(r"[A-Za-z]+(/[A-Za-z]+)*", section):
        sys.exit(f"'{args.section}' is not a settings section")
    body = nest(args.values)

    def has_list(node: Any) -> bool:
        return isinstance(node, list) or (isinstance(node, dict) and any(map(has_list, node.values())))

    if has_list(body):
        sys.exit("Sending a list replaces the whole list. Add or remove single entries with: "
                 + ", ".join([*DOMAIN_LISTS, *SELECTIONS]))
    write(args, "PATCH", f"{profile_path(args)}/{section}", body, f"Updated {section}.")


def cmd_rewrites(args: argparse.Namespace) -> None:
    base = f"{profile_path(args)}/rewrites"
    if args.action == "list":
        data = call("GET", base)["data"]
        dump(data) if args.json else table([[r["id"], r["name"], r["type"], r["content"]] for r in data])
    elif args.action == "add":
        if not (args.target and args.content):
            sys.exit("Usage: rewrites add HOSTNAME ADDRESS_OR_HOSTNAME")
        body = {"name": clean_domain(args.target), "content": args.content}
        write(args, "POST", base, body, f"{body['name']} now answers {args.content}.")
    else:
        if not args.target:
            sys.exit("Usage: rewrites remove ID (see: rewrites list)")
        write(args, "DELETE", f"{base}/{quote(args.target, safe='')}", None, f"Removed rewrite {args.target}.")


def cmd_clear_logs(args: argparse.Namespace) -> None:
    write(args, "DELETE", f"{profile_path(args)}/logs", None, "Cleared all logs and analytics for the profile.")


def cmd_api(args: argparse.Namespace) -> None:
    if not re.match(r"/(?!/)", args.path):
        sys.exit("The path must start with a single '/', e.g. /profiles")
    if args.method == "GET":
        dump(call("GET", args.path))
        return
    if not (args.write or args.dry_run):
        sys.exit(f"{args.method} changes things. Try --dry-run first, then add --write.")
    try:
        body = json.loads(args.data) if args.data else None
    except ValueError as e:
        sys.exit(f"--data is not valid JSON: {e}")
    write(args, args.method, args.path, body, "Done.")


# --- arguments --------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="NextDNS from the command line.")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--profile", help="profile ID or name (default: NEXTDNS_PROFILE, or your only profile)")
    shared.add_argument("--json", action="store_true", help="print JSON")
    writes = argparse.ArgumentParser(add_help=False)
    writes.add_argument("--dry-run", action="store_true", help="print the request without sending it")
    writes.add_argument("--yes", action="store_true", help="confirm a delete")
    window = argparse.ArgumentParser(add_help=False)
    window.add_argument("--from", dest="since", metavar="TIME", help="-6h, -7d, or a date or ISO timestamp (m = minutes, M = months)")
    window.add_argument("--to", dest="until", metavar="TIME")
    window.add_argument("--device", help="device ID or name")

    def add(name: str, func: Any, about: str, *parents: argparse.ArgumentParser) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=about, description=about, parents=[shared, *parents])
        p.set_defaults(func=func)
        return p

    add("profiles", cmd_profiles, "List profiles and your role in each.")
    p = add("show", cmd_show, "Print a profile's configuration, or one section of it.")
    p.add_argument("section", nargs="?", help="e.g. security, privacy, parentalControl, settings/logs, setup")
    add("usage", cmd_usage, "Queries this month across all profiles, against the free plan's limit.")

    p = add("top", cmd_top, "Most looked-up domains.", window)
    p.add_argument("--status", help=f"one or more, comma separated: {', '.join(STATUSES)}")
    p.add_argument("--reason", help="reason ID from: stats reasons")
    p.add_argument("--root", action="store_true", help="group subdomains together")
    p.add_argument("--limit", type=int, default=20)

    p = add("stats", cmd_stats, "Query counts by status, device, reason and so on.", window)
    p.add_argument("breakdown", choices=BREAKDOWNS)
    p.add_argument("--interval", help="counts over time, e.g. 1h or 1d (JSON)")
    p.add_argument("--limit", type=int, default=20)

    p = add("logs", cmd_logs, "Recent queries, newest first, with the reason for each block.", window)
    p.add_argument("search", nargs="?", help="part of a domain")
    p.add_argument("--status", choices=STATUSES)
    p.add_argument("--raw", action="store_true", help="every query and record type, ungrouped")
    p.add_argument("--limit", type=int, default=50)

    for name, full in DOMAIN_LISTS.items():
        p = add(name, cmd_domain_list, f"Read or change the {full}. Entries cover subdomains.", writes)
        p.add_argument("action", choices=("list", "add", "remove", "pause", "resume"))
        p.add_argument("domain", nargs="?")

    for name, path in SELECTIONS.items():
        p = add(name, cmd_selection, f"Read or change {path}.", writes)
        p.add_argument("action", choices=("list", "catalog", "add", "remove"))
        p.add_argument("item", nargs="?", help="ID to add or remove, or text to filter by")
        p.add_argument("--recreation", action="store_true", help="unblock during recreation time (services, categories)")

    p = add("set", cmd_set, "Change settings, e.g. set security nrd=true", writes)
    p.add_argument("section")
    p.add_argument("values", nargs="+", metavar="KEY=VALUE", help="dots reach nested fields: drop.ip=true")

    p = add("rewrites", cmd_rewrites, "Custom DNS answers.", writes)
    p.add_argument("action", choices=("list", "add", "remove"))
    p.add_argument("target", nargs="?", help="hostname to add, or rewrite ID to remove")
    p.add_argument("content", nargs="?", help="IPv4, IPv6 or hostname")

    add("clear-logs", cmd_clear_logs, "Permanently delete a profile's logs and analytics.", writes)

    p = add("api", cmd_api, "Call any endpoint.", writes)
    p.add_argument("method", type=str.upper, choices=("GET", "POST", "PATCH", "PUT", "DELETE"))
    p.add_argument("path", help="e.g. /profiles")
    p.add_argument("--data", help="JSON body")
    p.add_argument("--write", action="store_true", help="allow anything but GET")
    return parser


def join_times(argv: list[str]) -> list[str]:
    """'--from -7d' -> '--from=-7d'. Before Python 3.14, argparse takes -7d for an option."""
    out: list[str] = []
    for arg in argv:
        if out and out[-1] in ("--from", "--to") and re.match(r"-\d", arg):
            out[-1] += "=" + arg
        else:
            out.append(arg)
    return out


def main() -> None:
    parser = build_parser()
    args = parser.parse_args(join_times(sys.argv[1:]))
    if getattr(args, "limit", 1) < 1:
        parser.error("--limit must be at least 1")
    args.func(args)


if __name__ == "__main__":
    main()
