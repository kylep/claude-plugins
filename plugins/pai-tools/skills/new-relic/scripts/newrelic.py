#!/usr/bin/env python3
"""New Relic CLI: NRQL, entities, alerts, dashboards, synthetics, changes, ingest.

Wraps NerdGraph (New Relic's GraphQL API) and the Event, Metric and Log ingest
APIs. Stdlib only. `gql` and `schema` reach anything without a subcommand.

Setup:
  export NEW_RELIC_API_KEY="NRAK-..."        # user key; everything but send-*
  export NEW_RELIC_ACCOUNT_ID="1234567"      # optional; auto-detected if only one
  export NEW_RELIC_REGION="US"               # optional; US (default), EU or JP
  export NEW_RELIC_LICENSE_KEY="..."         # only for send-event/-metric/-log

Usage:
  newrelic.py whoami
  newrelic.py nrql "SELECT count(*) FROM Transaction SINCE 1 hour ago"
  newrelic.py <command> --help

Options accepted by every command: --account ID, --json.
Every command that writes accepts --dry-run. Every delete requires --yes.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ENDPOINTS = {
    "US": {
        "graphql": "https://api.newrelic.com/graphql",
        "event": "https://insights-collector.newrelic.com/v1/accounts/{account}/events",
        "metric": "https://metric-api.newrelic.com/metric/v1",
        "log": "https://log-api.newrelic.com/log/v1",
    },
    "EU": {
        "graphql": "https://api.eu.newrelic.com/graphql",
        "event": "https://insights-collector.eu01.nr-data.net/v1/accounts/{account}/events",
        "metric": "https://metric-api.eu.newrelic.com/metric/v1",
        "log": "https://log-api.eu.newrelic.com/log/v1",
    },
    # No JP Event API host appears in the docs, so send-event refuses JP.
    "JP": {
        "graphql": "https://api.jp.newrelic.com/graphql",
        "metric": "https://metric-api.jp.nr-data.net/metric/v1",
        "log": "https://log-api.jp.nr-data.net/log/v1",
    },
}

MAX_ATTEMPTS = 4
ASYNC_MAX_WAIT = 600


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------


def endpoint(kind: str) -> str:
    region = os.environ.get("NEW_RELIC_REGION", "US").upper()
    if region not in ENDPOINTS:
        sys.exit(f"NEW_RELIC_REGION must be US, EU or JP, not '{region}'")
    if kind not in ENDPOINTS[region]:
        sys.exit(f"No known {kind} endpoint for region {region}")
    return ENDPOINTS[region][kind]


def require_env(name: str, hint: str) -> str:
    value = os.environ.get(name)
    if not value:
        sys.exit(f"{name} environment variable is not set ({hint})")
    return value


def http_post(url: str, key: str, payload: Any, retry_5xx: bool) -> dict[str, Any]:
    """POST JSON. 429 is always retried; 5xx only when repeating is harmless."""
    body = json.dumps(payload).encode("utf-8")
    for attempt in range(1, MAX_ATTEMPTS + 1):
        req = Request(
            url,
            data=body,
            method="POST",
            headers={"Api-Key": key, "Content-Type": "application/json"},
        )
        try:
            with urlopen(req, timeout=120) as resp:
                raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else {}
        except HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")
            retryable = e.code == 429 or (e.code >= 500 and retry_5xx)
            if retryable and attempt < MAX_ATTEMPTS:
                wait = (e.headers or {}).get("Retry-After", "")
                time.sleep(min(int(wait), 60) if wait.isdigit() else 2**attempt)
                continue
            hint = ""
            if e.code in (401, 403):
                hint = "\nCheck the key type (user key for queries, license key for send-*) and NEW_RELIC_REGION."
            sys.exit(f"New Relic HTTP error {e.code}: {detail}{hint}")
        except URLError as e:
            sys.exit(f"Could not reach New Relic: {e.reason}")
    raise AssertionError("unreachable")


def format_errors(errors: list[dict]) -> str:
    lines = []
    for err in errors:
        cls = (err.get("extensions") or {}).get("errorClass")
        path = ".".join(str(p) for p in err.get("path") or [])
        prefix = f"[{cls}] " if cls else ""
        lines.append(f"{prefix}{err.get('message')}" + (f" (at {path})" if path else ""))
    return "\n".join(lines)


# One pattern, so whichever of a string or a comment starts first wins.
_STRINGS_AND_COMMENTS = re.compile(
    r'"""(?:\\"""|[\s\S])*?"""|"(?:\\.|[^"\\\n\r])*"|#[^\n\r]*'
)


def is_mutation(document: str) -> bool:
    """True unless every definition is recognisably a query or a fragment.

    This guards --write, so malformed or unfamiliar documents count as writes.
    """
    text = _STRINGS_AND_COMMENTS.sub(" ", document)
    if '"' in text:
        return True
    closers = {"{": "}", "(": ")", "[": "]"}
    expected: list[str] = []
    header, definitions = "", 0
    for ch in text:
        if ch in closers:
            if ch == "{" and not expected:
                if not re.fullmatch(r"((query|fragment)\b.*)?", header.strip(), re.S):
                    return True
                header = ""
                definitions += 1
            expected.append(closers[ch])
        elif ch in "})]":
            if not expected or expected.pop() != ch:
                return True
        elif not expected:
            header += ch
    return bool(expected or header.strip() or not definitions)


def gql_raw(query: str, variables: dict | None = None) -> dict[str, Any]:
    key = require_env("NEW_RELIC_API_KEY", "a user key, starting NRAK-")
    return http_post(
        endpoint("graphql"),
        key,
        {"query": query, "variables": variables or {}},
        retry_5xx=not is_mutation(query),
    )


def gql(query: str, variables: dict | None = None) -> dict[str, Any]:
    """Run a document. NerdGraph reports failures as HTTP 200 plus `errors`."""
    data = gql_raw(query, variables)
    if data.get("errors"):
        sys.exit(f"New Relic API error: {format_errors(data['errors'])}")
    return data.get("data") or {}


def mutate(args: argparse.Namespace, field: str, query: str, variables: dict) -> dict:
    """Run a mutation and return its payload, or print it under --dry-run.

    Mutation payloads carry their own error fields next to an HTTP 200 with no
    top-level `errors`, so a rejected write looks like a success unless these
    are checked.
    """
    if args.dry_run:
        print(json.dumps({"query": squash(query), "variables": variables}, indent=2))
        sys.exit(0)
    payload = gql(query, variables).get(field)
    if payload is None:
        sys.exit(f"New Relic returned no result for {field}; check that it took effect")
    problems = [e for e in payload.get("errors") or [] if e]
    if payload.get("error"):
        problems.append(payload["error"])
    if payload.get("failures"):
        problems.extend(payload["failures"])
    if problems:
        sys.exit(f"{field} was rejected: {json.dumps(problems)}")
    return payload


def squash(query: str) -> str:
    return re.sub(r"\s+", " ", query).strip()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def list_accounts() -> tuple[list[dict], int | None]:
    actor = gql("{ actor { accounts { id name } organization { storageAccountId } } }")["actor"]
    return actor["accounts"] or [], (actor.get("organization") or {}).get("storageAccountId")


def account_id(args: argparse.Namespace) -> int:
    """--account, then NEW_RELIC_ACCOUNT_ID, then the only non-storage account."""
    if args.account:
        return args.account
    env = os.environ.get("NEW_RELIC_ACCOUNT_ID")
    if env:
        if not env.isdigit():
            sys.exit(f"NEW_RELIC_ACCOUNT_ID must be a number, not '{env}'")
        return int(env)
    accounts, storage = list_accounts()
    candidates = [a for a in accounts if a["id"] != storage]
    if len(candidates) == 1:
        return candidates[0]["id"]
    if not candidates:
        sys.exit("This key cannot see any accounts")
    listing = "\n".join(f"  {a['id']}  {a['name']}" for a in candidates)
    sys.exit(f"Several accounts are visible. Pass --account or set NEW_RELIC_ACCOUNT_ID:\n{listing}")


def nrql_quote(value: str) -> str:
    """Quote a string for NRQL or an entity search."""
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def parse_pairs(items: list[str] | None, what: str) -> list[tuple[str, str]]:
    pairs = []
    for item in items or []:
        key, sep, value = item.partition("=")
        if not sep or not key:
            sys.exit(f"{what} must look like key=value, not '{item}'")
        pairs.append((key, value))
    return pairs


def read_json(path: str) -> Any:
    try:
        if path == "-":
            return json.load(sys.stdin)
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except OSError as e:
        sys.exit(f"Cannot read {path}: {e.strerror}")
    except json.JSONDecodeError as e:
        sys.exit(f"{path} is not valid JSON: {e}")


def when(ms: Any) -> str:
    if not isinstance(ms, (int, float)):
        return "-" if ms is None else str(ms)
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")


def time_window(hours: float | None) -> dict | None:
    if hours is None:
        return None
    now = int(time.time() * 1000)
    return {"startTime": now - int(hours * 3_600_000), "endTime": now}


def cell(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.6g}" if abs(value) < 1e6 else f"{value:.2f}"
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return str(value).replace("\n", " ")


def print_table(rows: list[dict], columns: list[str] | None = None) -> None:
    if columns is None:
        columns = list(dict.fromkeys(k for row in rows for k in row))
    grid = [columns] + [[cell(r.get(c)) for c in columns] for r in rows]
    widths = [max(len(line[i]) for line in grid) for i in range(len(columns))]
    for line in grid:
        print("  ".join(v.ljust(w) for v, w in zip(line, widths)).rstrip())


def emit(args: argparse.Namespace, rows: list[dict], columns: list[str] | None = None, empty: str = "No results.") -> None:
    if args.json:
        print(json.dumps(rows, indent=2))
    elif rows:
        print_table(rows, columns)
    else:
        print(empty)


def emit_one(args: argparse.Namespace, obj: dict, message: str) -> None:
    print(json.dumps(obj, indent=2) if args.json else message)


def paginate(fetch, limit: int | None = None) -> list[dict]:
    """Collect pages from fetch(cursor) -> (items, next_cursor)."""
    items: list[dict] = []
    cursor = None
    while True:
        page, cursor = fetch(cursor)
        items.extend(page or [])
        if limit is not None and len(items) >= limit:
            if cursor or len(items) > limit:
                print(f"Stopped at --limit {limit}; more results exist.", file=sys.stderr)
            return items[:limit]
        if not cursor:
            return items


def account_query(acct: int, body: str, params: str = "", **variables: Any) -> dict:
    """Query under actor.account and return the account object."""
    data = gql(
        f"query($account: Int!{params}) {{ actor {{ account(id: $account) {{ {body} }} }} }}",
        {"account": acct, **variables},
    )
    account = (data.get("actor") or {}).get("account")
    if not account:
        sys.exit(f"No access to account {acct}")
    return account


# ---------------------------------------------------------------------------
# Account and NRQL
# ---------------------------------------------------------------------------


def cmd_whoami(args: argparse.Namespace) -> None:
    actor = gql(
        "{ actor { user { id name email } organization { id name storageAccountId } accounts { id name } } }"
    )["actor"]
    if args.json:
        print(json.dumps(actor, indent=2))
        return
    user, org = actor["user"], actor.get("organization") or {}
    print(f"User:  {user.get('name')} <{user.get('email')}> (id {user['id']})")
    print(f"Org:   {org.get('name')} ({org.get('id')})")
    for a in actor["accounts"] or []:
        note = "  [internal storage account]" if a["id"] == org.get("storageAccountId") else ""
        print(f"Account {a['id']}  {a['name']}{note}")


NRQL_FIELDS = """
  results
  metadata { messages }
  queryProgress { queryId completed retryAfter retryDeadline }
"""


def run_nrql(acct: int, query: str, timeout: int | None = None, use_async: bool = False) -> dict:
    result = account_query(
        acct,
        f"nrql(query: $nrql, timeout: $timeout, async: $async) {{ {NRQL_FIELDS} }}",
        ", $nrql: Nrql!, $timeout: Seconds, $async: Boolean",
        nrql=query,
        timeout=timeout,
        **{"async": use_async},
    )["nrql"]
    waited = 0
    query_id = (result.get("queryProgress") or {}).get("queryId")
    while use_async and not (result.get("queryProgress") or {}).get("completed", True):
        progress = result["queryProgress"]
        query_id = progress.get("queryId") or query_id
        if waited >= ASYNC_MAX_WAIT:
            sys.exit(f"Async query {query_id} still running after {ASYNC_MAX_WAIT}s")
        pause = max(progress.get("retryAfter") or 5, 1)
        time.sleep(pause)
        waited += pause
        result = account_query(
            acct,
            f"nrqlQueryProgress(queryId: $id) {{ {NRQL_FIELDS} }}",
            ", $id: ID!",
            id=query_id,
        )["nrqlQueryProgress"]
    return result


def flatten_rows(rows: list[dict]) -> list[dict]:
    """Drop the `facet` column when the same values appear under their own names."""
    out = []
    for row in rows:
        row = dict(row)
        facet = row.get("facet")
        parts = facet if isinstance(facet, list) else [facet]
        others = [v for k, v in row.items() if k != "facet"]
        if "facet" in row and all(p in others for p in parts):
            del row["facet"]
        for key in ("beginTimeSeconds", "endTimeSeconds"):
            if isinstance(row.get(key), (int, float)):
                row[key] = when(row[key] * 1000)
        if isinstance(row.get("timestamp"), (int, float)):
            row["timestamp"] = when(row["timestamp"])
        out.append(row)
    return out


def cmd_nrql(args: argparse.Namespace) -> None:
    query = sys.stdin.read().strip() if args.query == "-" else args.query
    result = run_nrql(account_id(args), query, args.timeout, args.use_async)
    for message in (result.get("metadata") or {}).get("messages") or []:
        print(f"note: {message}", file=sys.stderr)
    rows = result.get("results") or []
    if args.csv:
        columns = list(dict.fromkeys(k for row in rows for k in row))
        writer = csv.writer(sys.stdout)
        writer.writerow(columns)
        for row in rows:
            writer.writerow(
                [json.dumps(v) if isinstance(v, (dict, list)) else v for v in (row.get(c) for c in columns)]
            )
        return
    emit(args, rows if args.json else flatten_rows(rows))
    if len(rows) >= 10 and "facet" in rows[0] and not re.search(r"\blimit\b", query, re.I):
        print("note: FACET returns 10 groups by default; add LIMIT MAX for more.", file=sys.stderr)


def cmd_event_types(args: argparse.Namespace) -> None:
    rows = run_nrql(account_id(args), f"SHOW EVENT TYPES SINCE {args.since}").get("results") or []
    emit(args, rows, ["eventType"], "No event types reported data.")


def cmd_attributes(args: argparse.Namespace) -> None:
    query = f"SELECT keyset() FROM `{args.event_type}` SINCE {args.since}"
    rows = run_nrql(account_id(args), query).get("results") or []
    merged: dict[str, set[str]] = {}
    for row in rows:
        merged.setdefault(row["key"], set()).add(row["type"])
    out = [{"attribute": k, "type": "|".join(sorted(v))} for k, v in sorted(merged.items())]
    emit(args, out, ["attribute", "type"], f"No attributes found for {args.event_type} since {args.since}.")


def cmd_logs(args: argparse.Namespace) -> None:
    where = []
    if args.contains:
        where.append(f"message LIKE {nrql_quote('%' + args.contains + '%')}")
    if args.level:
        where.append(f"level IN ({', '.join(nrql_quote(v) for v in args.level.split(','))})")
    if args.where:
        where.append(f"({args.where})")
    clause = f" WHERE {' AND '.join(where)}" if where else ""
    query = f"SELECT * FROM Log{clause} SINCE {args.since} LIMIT {args.limit}"
    rows = run_nrql(account_id(args), query).get("results") or []
    if args.json:
        print(json.dumps(rows, indent=2))
        return
    if not rows:
        print("No matching logs.")
    for row in rows:
        source = row.get("service.name") or row.get("entity.name") or row.get("hostname") or "-"
        print(f"{when(row.get('timestamp'))} {row.get('level') or '-'} {source}: {cell(row.get('message'))}")


def cmd_usage(args: argparse.Namespace) -> None:
    query = (
        "SELECT latest(month), latest(consumption), latest(billableConsumption), latest(freeLimit) "
        "FROM NrMTDConsumption FACET metric SINCE 2 days ago LIMIT MAX"
    )
    rows = run_nrql(account_id(args), query).get("results") or []
    out = [
        {
            "metric": r.get("metric") or r.get("facet"),
            "month": r.get("latest.month"),
            "used": r.get("latest.consumption"),
            "billable": r.get("latest.billableConsumption"),
            "free_limit": r.get("latest.freeLimit"),
        }
        for r in rows
    ]
    emit(args, out, empty="No usage has been recorded in the last 2 days.")


def cmd_audit(args: argparse.Namespace) -> None:
    query = (
        "SELECT timestamp, actionIdentifier, actorEmail, actorType, description, targetType, targetId "
        f"FROM NrAuditEvent SINCE {args.since} LIMIT {args.limit}"
    )
    rows = run_nrql(account_id(args), query).get("results") or []
    columns = ["timestamp", "actionIdentifier", "actorEmail", "description"]
    emit(args, rows if args.json else flatten_rows(rows), columns, "No audit events.")


# ---------------------------------------------------------------------------
# Entities, tags, traces
# ---------------------------------------------------------------------------


def entity_query(args: argparse.Namespace) -> str:
    if args.query:
        return args.query
    clauses = []
    if args.name:
        clauses.append(f"name LIKE {nrql_quote(args.name)}")
    if args.domain:
        clauses.append(f"domain = {nrql_quote(args.domain.upper())}")
    if args.type:
        clauses.append(f"type = {nrql_quote(args.type.upper())}")
    if args.severity:
        clauses.append(f"alertSeverity = {nrql_quote(args.severity)}")
    if args.not_reporting:
        clauses.append("reporting = 'false'")
    if args.account:
        clauses.append(f"accountId = {args.account}")
    for key, value in parse_pairs(args.tag, "--tag"):
        clauses.append(f"tags.`{key}` = {nrql_quote(value)}")
    return " AND ".join(clauses) or "id IS NOT NULL"


def search_entities(query: str, fields: str, limit: int | None) -> list[dict]:
    def fetch(cursor):
        results = gql(
            f"""query($q: String!, $cursor: String) {{
              actor {{ entitySearch(query: $q) {{
                results(cursor: $cursor) {{ nextCursor entities {{ {fields} }} }}
              }} }} }}""",
            {"q": query, "cursor": cursor},
        )["actor"]["entitySearch"]["results"]
        return results["entities"], results["nextCursor"]

    return paginate(fetch, limit)


def cmd_entities(args: argparse.Namespace) -> None:
    query = entity_query(args)
    if args.count:
        search = gql(
            "query($q: String!) { actor { entitySearch(query: $q) { count types { domain type count } } } }",
            {"q": query},
        )["actor"]["entitySearch"]
        emit(args, search["types"] or [], ["domain", "type", "count"], "No entities match.")
        return
    fields = "guid name accountId domain type reporting alertSeverity permalink"
    rows = search_entities(query, fields, args.limit)
    emit(args, rows, ["name", "domain", "type", "reporting", "alertSeverity", "guid"], "No entities match.")


def cmd_entity(args: argparse.Namespace) -> None:
    entity = gql(
        """query($guid: EntityGuid!) { actor { entity(guid: $guid) {
          guid name accountId domain type reporting alertSeverity permalink
          firstIndexedAt lastReportingChangeAt
          tags { key values }
          recentAlertViolations(count: 5) { label level openedAt closedAt violationUrl }
          goldenMetrics { metrics { name title unit query } }
        } } }""",
        {"guid": args.guid},
    )["actor"]["entity"]
    if not entity:
        sys.exit(f"No entity with GUID {args.guid}")
    if args.json:
        print(json.dumps(entity, indent=2))
        return
    print(f"{entity['name']}  [{entity['domain']}/{entity['type']}]")
    print(f"  GUID:      {entity['guid']}")
    print(f"  Account:   {entity['accountId']}")
    print(f"  Reporting: {entity['reporting']}   Alerts: {entity['alertSeverity']}")
    print(f"  Link:      {entity['permalink']}")
    for tag in entity["tags"] or []:
        print(f"  tag {tag['key']} = {', '.join(tag['values'] or [])}")
    for v in entity["recentAlertViolations"] or []:
        state = f"closed {when(v['closedAt'])}" if v["closedAt"] else "OPEN"
        print(f"  alert {v['level']} {v['label']}: opened {when(v['openedAt'])}, {state}")
    names = [m["name"] for m in (entity["goldenMetrics"] or {}).get("metrics") or []]
    if names:
        print(f"  Golden metrics: {', '.join(names)}")


def cmd_golden_metrics(args: argparse.Namespace) -> None:
    entity = gql(
        """query($guid: EntityGuid!, $since: Nrql) { actor { entity(guid: $guid) {
          accountId goldenMetrics(timeWindow: { since: $since }) { metrics { name title unit query } }
        } } }""",
        {"guid": args.guid, "since": args.since},
    )["actor"]["entity"]
    if not entity:
        sys.exit(f"No entity with GUID {args.guid}")
    out = []
    for metric in (entity["goldenMetrics"] or {}).get("metrics") or []:
        # The stored queries chart over time; without TIMESERIES they return a total.
        query = re.sub(r"\s+TIMESERIES(\s+(AUTO|MAX|\d+\s+\w+))?", "", metric["query"], flags=re.I)
        rows = run_nrql(entity["accountId"], query).get("results") or []
        values = {k: v for k, v in (rows[0] if rows else {}).items() if k != "facet"}
        value = next(iter(values.values())) if len(values) == 1 else (values or None)
        out.append({"metric": metric["title"], "value": value, "unit": metric["unit"], "query": query})
    emit(args, out, ["metric", "value", "unit"], "This entity type has no golden metrics.")


def cmd_related(args: argparse.Namespace) -> None:
    def fetch(cursor):
        entity = gql(
            """query($guid: EntityGuid!, $cursor: String, $dir: EntityRelationshipEdgeDirection) {
              actor { entity(guid: $guid) {
                relatedEntities(cursor: $cursor, filter: { direction: $dir }) { nextCursor results {
                  type source { guid entity { name type } } target { guid entity { name type } }
                } } } } }""",
            {"guid": args.guid, "cursor": cursor, "dir": args.direction},
        )["actor"]["entity"]
        if not entity:
            sys.exit(f"No entity with GUID {args.guid}")
        return entity["relatedEntities"]["results"], entity["relatedEntities"]["nextCursor"]

    out = []
    for edge in paginate(fetch, args.limit):
        outbound = edge["source"]["guid"] == args.guid
        other = edge["target"] if outbound else edge["source"]
        info = other.get("entity") or {}
        out.append(
            {
                "direction": "outbound" if outbound else "inbound",
                "relationship": edge["type"],
                "name": info.get("name"),
                "type": info.get("type"),
                "guid": other["guid"],
            }
        )
    emit(args, out, empty="No related entities.")


def cmd_tag(args: argparse.Namespace) -> None:
    grouped: dict[str, list[str]] = {}
    for key, value in parse_pairs(args.tags, "Tags"):
        grouped.setdefault(key, []).append(value)
    mutate(
        args,
        "taggingAddTagsToEntity",
        """mutation($guid: EntityGuid!, $tags: [TaggingTagInput!]!) {
          taggingAddTagsToEntity(guid: $guid, tags: $tags) { errors { message type } } }""",
        {"guid": args.guid, "tags": [{"key": k, "values": v} for k, v in grouped.items()]},
    )
    print(f"Tagged {args.guid}")


def cmd_untag(args: argparse.Namespace) -> None:
    mutate(
        args,
        "taggingDeleteTagFromEntity",
        """mutation($guid: EntityGuid!, $keys: [String!]!) {
          taggingDeleteTagFromEntity(guid: $guid, tagKeys: $keys) { errors { message type } } }""",
        {"guid": args.guid, "keys": args.keys},
    )
    print(f"Removed {', '.join(args.keys)} from {args.guid}")


def cmd_trace(args: argparse.Namespace) -> None:
    trace = gql(
        """query($id: String!) { actor { distributedTracing { trace(traceId: $id) {
          id timestamp durationMs backendDurationMs entityCount entities { name }
          spans { id parentId name durationMs timestamp entityGuid }
        } } } }""",
        {"id": args.trace_id},
    )["actor"]["distributedTracing"]["trace"]
    if not trace:
        sys.exit(f"No trace {args.trace_id}")
    if args.json:
        print(json.dumps(trace, indent=2))
        return
    print(f"Trace {trace['id']}  {when(trace['timestamp'])}  {cell(trace['durationMs'])} ms")
    print(f"Entities: {', '.join(e['name'] or '-' for e in trace['entities'])}")
    ids = {s["id"] for s in trace["spans"]}
    children: dict[Any, list[dict]] = {}
    for span in sorted(trace["spans"], key=lambda s: s["timestamp"]):
        parent = span["parentId"] if span["parentId"] in ids else None
        children.setdefault(parent, []).append(span)
    stack = [(s, 0) for s in reversed(children.get(None, []))]
    while stack:
        span, depth = stack.pop()
        print(f"{'  ' * depth}- {span['name']}  {cell(span['durationMs'])} ms")
        stack.extend((c, depth + 1) for c in reversed(children.get(span["id"], [])))


# ---------------------------------------------------------------------------
# Alerts: policies, conditions, issues, muting rules
# ---------------------------------------------------------------------------


def cmd_policies(args: argparse.Namespace) -> None:
    acct = account_id(args)
    # An explicit null nameLike matches nothing, so the key is left out instead.
    criteria = {"nameLike": args.name} if args.name else {}

    def fetch(cursor):
        found = account_query(
            acct,
            """alerts { policiesSearch(cursor: $cursor, searchCriteria: $criteria) {
              nextCursor policies { id name incidentPreference entityGuid } } }""",
            ", $cursor: String, $criteria: AlertsPoliciesSearchCriteriaInput",
            cursor=cursor,
            criteria=criteria,
        )["alerts"]["policiesSearch"]
        return found["policies"], found["nextCursor"]

    emit(args, paginate(fetch), ["id", "name", "incidentPreference"], "No alert policies.")


def cmd_create_policy(args: argparse.Namespace) -> None:
    policy = mutate(
        args,
        "alertsPolicyCreate",
        """mutation($account: Int!, $policy: AlertsPolicyInput!) {
          alertsPolicyCreate(accountId: $account, policy: $policy) { id name incidentPreference } }""",
        {
            "account": account_id(args),
            "policy": {"name": args.name, "incidentPreference": args.incident_preference},
        },
    )
    emit_one(args, policy, f"Created policy {policy['id']}: {policy['name']}")


def cmd_update_policy(args: argparse.Namespace) -> None:
    changes = {"name": args.name, "incidentPreference": args.incident_preference}
    changes = {k: v for k, v in changes.items() if v is not None}
    if not changes:
        sys.exit("Nothing to change: pass --name or --incident-preference")
    policy = mutate(
        args,
        "alertsPolicyUpdate",
        """mutation($account: Int!, $id: ID!, $policy: AlertsPolicyUpdateInput!) {
          alertsPolicyUpdate(accountId: $account, id: $id, policy: $policy) { id name incidentPreference } }""",
        {"account": account_id(args), "id": args.id, "policy": changes},
    )
    emit_one(args, policy, f"Updated policy {policy['id']}: {policy['name']}")


CONDITION_FIELDS = """
  id name type enabled policyId description runbookUrl entityGuid violationTimeLimitSeconds
  nrql { query dataAccountId }
  signal { aggregationWindow aggregationMethod aggregationDelay aggregationTimer slideBy fillOption fillValue }
  expiration { expirationDuration openViolationOnExpiration closeViolationsOnExpiration }
  terms { operator priority threshold thresholdDuration thresholdOccurrences }
  ... on AlertsNrqlBaselineCondition { baselineDirection signalSeasonality }
"""


def describe_term(term: dict) -> str:
    return (
        f"{term['priority']} when {term['operator']} {cell(term['threshold'])} "
        f"for {term['thresholdDuration']}s ({term['thresholdOccurrences']})"
    )


def cmd_conditions(args: argparse.Namespace) -> None:
    acct = account_id(args)
    criteria = {k: v for k, v in (("policyId", args.policy), ("nameLike", args.name)) if v}

    def fetch(cursor):
        found = account_query(
            acct,
            f"""alerts {{ nrqlConditionsSearch(cursor: $cursor, searchCriteria: $criteria) {{
              nextCursor nrqlConditions {{ {CONDITION_FIELDS} }} }} }}""",
            ", $cursor: String, $criteria: AlertsNrqlConditionsSearchCriteriaInput",
            cursor=cursor,
            criteria=criteria,
        )["alerts"]["nrqlConditionsSearch"]
        return found["nrqlConditions"], found["nextCursor"]

    rows = paginate(fetch)
    if args.json:
        print(json.dumps(rows, indent=2))
        return
    if not rows:
        print("No NRQL conditions.")
    for c in rows:
        print(f"{c['id']}  {c['name']}  [{c['type']}, policy {c['policyId']}]{'' if c['enabled'] else ' DISABLED'}")
        print(f"    {squash(c['nrql']['query'])}")
        for term in c["terms"]:
            print(f"    {describe_term(term)}")


def build_condition(args: argparse.Namespace, creating: bool) -> dict:
    """Build a condition input from flags. On update, only passed flags are sent."""
    condition: dict[str, Any] = {}
    for key, value in (
        ("name", args.name),
        ("description", args.description),
        ("runbookUrl", args.runbook_url),
        ("violationTimeLimitSeconds", args.violation_time_limit),
    ):
        if value is not None:
            condition[key] = value
    if args.query:
        condition["nrql"] = {"query": args.query}

    terms = []
    for priority, threshold in (("CRITICAL", args.critical), ("WARNING", args.warning)):
        if threshold is not None:
            terms.append(
                {
                    "priority": priority,
                    "operator": args.operator,
                    "threshold": threshold,
                    "thresholdDuration": args.duration,
                    "thresholdOccurrences": args.occurrences,
                }
            )
    if terms:
        condition["terms"] = terms

    signal: dict[str, Any] = {}
    if args.window is not None:
        signal["aggregationWindow"] = args.window
    if args.method is not None:
        signal["aggregationMethod"] = args.method
        # EVENT_TIMER waits on a timer; the other two methods wait a fixed delay.
        signal["aggregationTimer" if args.method == "EVENT_TIMER" else "aggregationDelay"] = args.delay
    if args.fill is not None:
        if args.fill in ("NONE", "LAST_VALUE"):
            signal["fillOption"] = args.fill
        else:
            try:
                signal.update(fillOption="STATIC", fillValue=float(args.fill))
            except ValueError:
                sys.exit(f"--fill must be NONE, LAST_VALUE or a number, not '{args.fill}'")
    if signal:
        condition["signal"] = signal

    if args.signal_lost_after is not None:
        condition["expiration"] = {
            "expirationDuration": args.signal_lost_after,
            "openViolationOnExpiration": args.signal_lost_action == "open",
            "closeViolationsOnExpiration": args.signal_lost_action == "close",
        }
    if creating:
        condition["enabled"] = not args.disabled
    elif args.enabled is not None:
        condition["enabled"] = args.enabled
    return condition


def cmd_create_condition(args: argparse.Namespace) -> None:
    if args.critical is None and args.warning is None:
        sys.exit("Pass at least one of --critical or --warning")
    kind = "Baseline" if args.baseline else "Static"
    if args.baseline and args.operator != "ABOVE":
        sys.exit("Baseline conditions only support --operator ABOVE; use --baseline LOWER_ONLY for drops")
    condition = build_condition(args, creating=True)
    if args.baseline:
        condition["baselineDirection"] = args.baseline
    field = f"alertsNrqlCondition{kind}Create"
    created = mutate(
        args,
        field,
        f"""mutation($account: Int!, $policy: ID!, $condition: AlertsNrqlCondition{kind}Input!) {{
          {field}(accountId: $account, policyId: $policy, condition: $condition) {{ id name enabled }} }}""",
        {"account": account_id(args), "policy": args.policy, "condition": condition},
    )
    emit_one(args, created, f"Created {kind.lower()} condition {created['id']}: {created['name']}")


def cmd_update_condition(args: argparse.Namespace) -> None:
    acct = account_id(args)
    if args.method is None and args.delay is not None:
        sys.exit("--delay needs --method, because the method decides which field it sets")
    if args.critical is not None or args.warning is not None:
        missing = [f for f in ("operator", "duration", "occurrences") if getattr(args, f) is None]
        if missing:
            sys.exit(
                "Thresholds are replaced as a set, so also pass: "
                + ", ".join(f"--{m}" for m in missing)
            )
    condition = build_condition(args, creating=False)
    if args.method is not None and args.delay is None:
        sys.exit("--method needs --delay")
    if not condition:
        sys.exit("Nothing to change")
    current = account_query(
        acct, "alerts { nrqlCondition(id: $id) { type } }", ", $id: ID!", id=args.id
    )["alerts"]["nrqlCondition"]
    if not current:
        sys.exit(f"No NRQL condition {args.id}")
    if current["type"] not in ("STATIC", "BASELINE"):
        sys.exit(f"{current['type']} conditions are not supported; use gql")
    kind = current["type"].title()
    field = f"alertsNrqlCondition{kind}Update"
    updated = mutate(
        args,
        field,
        f"""mutation($account: Int!, $id: ID!, $condition: AlertsNrqlConditionUpdate{kind}Input!) {{
          {field}(accountId: $account, id: $id, condition: $condition) {{ id name enabled }} }}""",
        {"account": acct, "id": args.id, "condition": condition},
    )
    emit_one(args, updated, f"Updated condition {updated['id']}: {updated['name']} (enabled={updated['enabled']})")


def cmd_issues(args: argparse.Namespace) -> None:
    acct = account_id(args)
    filters: dict[str, Any] = {}
    if args.state != "ALL":
        filters["states"] = ["CREATED", "ACTIVATED"] if args.state == "OPEN" else [args.state]
    if args.priority:
        filters["priority"] = [args.priority]
    if args.entity:
        filters["entityGuids"] = [args.entity]

    def fetch(cursor):
        found = account_query(
            acct,
            """aiIssues { issues(cursor: $cursor, filter: $filter, timeWindow: $window) { nextCursor issues {
              issueId title priority state createdAt activatedAt closedAt acknowledgedAt acknowledgedBy
              entityNames entityGuids policyName conditionName incidentIds totalIncidents mutingState
            } } }""",
            ", $cursor: String, $filter: AiIssuesFilterIssues, $window: TimeWindowInput",
            cursor=cursor,
            filter=filters,
            window=time_window(args.hours),
        )["aiIssues"]["issues"]
        return found["issues"], found["nextCursor"]

    rows = paginate(fetch, args.limit)
    if args.json:
        print(json.dumps(rows, indent=2))
        return
    if not rows:
        kind = "" if args.state == "ALL" else f"{args.state.lower()} "
        print(f"No {kind}issues in the last {args.hours:g}h.")
    for i in rows:
        acked = f", acked by {i['acknowledgedBy']}" if i["acknowledgedAt"] else ""
        print(f"{i['priority']} {i['state']}  {'; '.join(i['title'])}")
        print(f"    id {i['issueId']}  created {when(i['createdAt'])}  incidents {i['totalIncidents']}{acked}")
        if i["entityNames"]:
            print(f"    entities: {', '.join(i['entityNames'])}")


ISSUE_ACTIONS = {
    "ack-issue": "aiIssuesAckIssue",
    "unack-issue": "aiIssuesUnackIssue",
    "resolve-issue": "aiIssuesResolveIssue",
}


def cmd_issue_action(args: argparse.Namespace) -> None:
    field = ISSUE_ACTIONS[args.command]
    result = mutate(
        args,
        field,
        f"""mutation($account: Int!, $id: ID!) {{
          {field}(accountId: $account, issueId: $id) {{ error result {{ action issueId }} }} }}""",
        {"account": account_id(args), "id": args.id},
    )["result"]
    if not result:
        sys.exit(f"{field} returned no result for {args.id}")
    print(f"{result['action']} {result['issueId']}")


def cmd_muting_rules(args: argparse.Namespace) -> None:
    rows = account_query(
        account_id(args),
        """alerts { mutingRules { id name enabled status description
          condition { operator conditions { attribute operator values } }
          schedule { startTime endTime timeZone repeat weeklyRepeatDays } } }""",
    )["alerts"]["mutingRules"]
    emit(args, rows or [], ["id", "name", "enabled", "status", "condition"], "No muting rules.")


def naive_datetime(value: str) -> str:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"'{value}' is not a time like 2026-01-31T22:00:00")
    if parsed.tzinfo:
        raise argparse.ArgumentTypeError("give local time without an offset; set the zone with --timezone")
    return parsed.replace(microsecond=0).isoformat()


def cmd_create_muting_rule(args: argparse.Namespace) -> None:
    conditions = []
    for text in args.match:
        parts = text.split(" ", 2)
        if len(parts) < 2 or (len(parts) == 2 and parts[1] not in ("IS_BLANK", "IS_NOT_BLANK", "ANY")):
            sys.exit(f"--match must look like 'policyId EQUALS 123', not '{text}'")
        values = parts[2] if len(parts) == 3 else ""
        multi = parts[1] in ("IN", "NOT_IN")
        conditions.append(
            {
                "attribute": parts[0],
                "operator": parts[1],
                "values": [v.strip() for v in values.split(",")] if multi else ([values] if values else []),
            }
        )
    rule: dict[str, Any] = {
        "name": args.name,
        "enabled": not args.disabled,
        "condition": {"operator": args.join, "conditions": conditions},
    }
    if args.description:
        rule["description"] = args.description
    if args.start or args.end:
        rule["schedule"] = {"timeZone": args.timezone}
        if args.start:
            rule["schedule"]["startTime"] = args.start
        if args.end:
            rule["schedule"]["endTime"] = args.end
    created = mutate(
        args,
        "alertsMutingRuleCreate",
        """mutation($account: Int!, $rule: AlertsMutingRuleInput!) {
          alertsMutingRuleCreate(accountId: $account, rule: $rule) { id name status } }""",
        {"account": account_id(args), "rule": rule},
    )
    emit_one(args, created, f"Created muting rule {created['id']}: {created['name']} ({created['status']})")


# ---------------------------------------------------------------------------
# Notifications: destinations, channels, workflows
# ---------------------------------------------------------------------------

NOTIFICATION_ERROR = """error {
  ... on AiNotificationsResponseError { description details type }
  ... on AiNotificationsDataValidationError { details fields { field message } }
  ... on AiNotificationsConstraintsError { constraints { name dependencies } }
}"""


def list_notifications(args: argparse.Namespace, kind: str, fields: str) -> list[dict]:
    acct = account_id(args)

    def fetch(cursor):
        found = account_query(
            acct,
            f"""aiNotifications {{ {kind}(cursor: $cursor) {{
              nextCursor error {{ description details }} entities {{ {fields} }} }} }}""",
            ", $cursor: String",
            cursor=cursor,
        )["aiNotifications"][kind]
        if found["error"]:
            sys.exit(f"New Relic API error: {json.dumps(found['error'])}")
        return found["entities"], found["nextCursor"]

    return paginate(fetch)


def cmd_destinations(args: argparse.Namespace) -> None:
    rows = list_notifications(args, "destinations", "id name type active status properties { key value }")
    emit(args, rows, ["id", "name", "type", "active", "status"], "No destinations.")


def cmd_channels(args: argparse.Namespace) -> None:
    rows = list_notifications(
        args, "channels", "id name type active status destinationId product properties { key value }"
    )
    emit(args, rows, ["id", "name", "type", "active", "status", "destinationId"], "No channels.")


def cmd_create_destination(args: argparse.Namespace) -> None:
    key = {"EMAIL": "email", "WEBHOOK": "url"}[args.type]
    created = mutate(
        args,
        "aiNotificationsCreateDestination",
        f"""mutation($account: Int!, $destination: AiNotificationsDestinationInput!) {{
          aiNotificationsCreateDestination(accountId: $account, destination: $destination) {{
            destination {{ id name type }} {NOTIFICATION_ERROR} }} }}""",
        {
            "account": account_id(args),
            "destination": {
                "type": args.type,
                "name": args.name,
                "properties": [{"key": key, "value": args.target}],
            },
        },
    )["destination"]
    emit_one(args, created, f"Created {created['type']} destination {created['id']}: {created['name']}")


DEFAULT_WEBHOOK_PAYLOAD = """{
  "id": {{ json issueId }},
  "title": {{ json annotations.title.[0] }},
  "priority": {{ json priority }},
  "state": {{ json state }},
  "url": {{ json issuePageUrl }}
}"""


def cmd_create_channel(args: argparse.Namespace) -> None:
    properties = [{"key": k, "value": v} for k, v in parse_pairs(args.property, "--property")]
    if args.type == "WEBHOOK" and not any(p["key"] == "payload" for p in properties):
        properties.append({"key": "payload", "value": DEFAULT_WEBHOOK_PAYLOAD, "label": "Payload Template"})
    created = mutate(
        args,
        "aiNotificationsCreateChannel",
        f"""mutation($account: Int!, $channel: AiNotificationsChannelInput!) {{
          aiNotificationsCreateChannel(accountId: $account, channel: $channel) {{
            channel {{ id name type }} {NOTIFICATION_ERROR} }} }}""",
        {
            "account": account_id(args),
            "channel": {
                "type": args.type,
                "name": args.name,
                "destinationId": args.destination,
                # IINT is the product that workflows draw their channels from.
                "product": "IINT",
                "properties": properties,
            },
        },
    )["channel"]
    emit_one(args, created, f"Created {created['type']} channel {created['id']}: {created['name']}")


def cmd_workflows(args: argparse.Namespace) -> None:
    acct = account_id(args)

    def fetch(cursor):
        found = account_query(
            acct,
            """aiWorkflows { workflows(cursor: $cursor) { nextCursor entities {
              id name workflowEnabled destinationsEnabled mutingRulesHandling lastRun
              issuesFilter { predicates { attribute operator values } }
              destinationConfigurations { channelId name type notificationTriggers }
            } } }""",
            ", $cursor: String",
            cursor=cursor,
        )["aiWorkflows"]["workflows"]
        return found["entities"], found["nextCursor"]

    rows = paginate(fetch)
    if args.json:
        print(json.dumps(rows, indent=2))
        return
    if not rows:
        print("No workflows.")
    for w in rows:
        print(f"{w['id']}  {w['name']}{'' if w['workflowEnabled'] else '  DISABLED'}  last run {when(w['lastRun'])}")
        for p in w["issuesFilter"]["predicates"]:
            print(f"    when {p['attribute']} {p['operator']} {', '.join(p['values'])}")
        for d in w["destinationConfigurations"]:
            print(f"    -> {d['type']} {d['name']} (channel {d['channelId']})")


def cmd_create_workflow(args: argparse.Namespace) -> None:
    predicates = []
    if args.policy:
        predicates.append(
            {"attribute": "labels.policyIds", "operator": "EXACTLY_MATCHES", "values": args.policy}
        )
    if args.priority:
        predicates.append({"attribute": "priority", "operator": "EQUAL", "values": args.priority})
    if not predicates and not args.all_issues:
        sys.exit("Pass --policy or --priority to filter, or --all-issues to notify on everything")
    created = mutate(
        args,
        "aiWorkflowsCreateWorkflow",
        """mutation($account: Int!, $workflow: AiWorkflowsCreateWorkflowInput!) {
          aiWorkflowsCreateWorkflow(accountId: $account, createWorkflowData: $workflow) {
            workflow { id name } errors { description type } } }""",
        {
            "account": account_id(args),
            "workflow": {
                "name": args.name,
                "workflowEnabled": not args.disabled,
                "destinationsEnabled": True,
                "mutingRulesHandling": "DONT_NOTIFY_FULLY_MUTED_ISSUES",
                "issuesFilter": {"name": f"{args.name} filter", "type": "FILTER", "predicates": predicates},
                "destinationConfigurations": [
                    {"channelId": c, "notificationTriggers": ["ACTIVATED", "CLOSED"]} for c in args.channel
                ],
            },
        },
    )["workflow"]
    emit_one(args, created, f"Created workflow {created['id']}: {created['name']}")


# ---------------------------------------------------------------------------
# Dashboards
# ---------------------------------------------------------------------------


def cmd_dashboards(args: argparse.Namespace) -> None:
    query = "type = 'DASHBOARD'"
    if args.name:
        query += f" AND name LIKE {nrql_quote(args.name)}"
    if args.account:
        query += f" AND accountId = {args.account}"
    fields = "guid name accountId permalink ... on DashboardEntityOutline { dashboardParentGuid permissions updatedAt }"
    rows = search_entities(query, fields, None)
    # Pages of a multi-page dashboard are listed as dashboards with a parent.
    rows = [r for r in rows if not r.get("dashboardParentGuid")]
    emit(args, rows, ["name", "permissions", "updatedAt", "guid"], "No dashboards.")


def drop_nulls(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: drop_nulls(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [drop_nulls(v) for v in value]
    return value


def to_dashboard_input(entity: dict) -> dict:
    """Convert a dashboard entity into the shape create and update accept."""
    pages = []
    for page in entity["pages"] or []:
        widgets = []
        for w in page["widgets"] or []:
            widget = {
                **{k: w.get(k) for k in ("id", "title", "description", "layout", "link", "visualization")},
                "linkedEntityGuids": [e["guid"] for e in w.get("linkedEntities") or []] or None,
            }
            widget = drop_nulls(widget)
            # Nulls inside a widget's own configuration can be meaningful.
            widget["rawConfiguration"] = w["rawConfiguration"]
            widgets.append(widget)
        pages.append(
            {**drop_nulls({k: page.get(k) for k in ("guid", "name", "description")}), "widgets": widgets}
        )
    head = drop_nulls({k: entity.get(k) for k in ("name", "description", "permissions")})
    return {**head, "pages": pages, "variables": drop_nulls(entity.get("variables") or [])}


def fetch_dashboard(guid: str) -> dict:
    entity = gql(
        """query($guid: EntityGuid!) { actor { entity(guid: $guid) { ... on DashboardEntity {
          name description permissions
          pages { guid name description widgets {
            id title description layout { column row width height } link { url }
            linkedEntities { guid } visualization { id } rawConfiguration } }
          variables { name title type isMultiSelection replacementStrategy
            defaultValues { value { string } } items { title value } nrqlQuery { accountIds query }
            options { excluded hiddenOnVariablesBar ignoreTimeRange showApplyAction } }
        } } } }""",
        {"guid": guid},
    )["actor"]["entity"]
    if not entity:
        sys.exit(f"No dashboard with GUID {guid}")
    return to_dashboard_input(entity)


def cmd_get_dashboard(args: argparse.Namespace) -> None:
    dashboard = fetch_dashboard(args.guid)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(dashboard, fh, indent=2)
            fh.write("\n")
        print(f"Wrote {dashboard['name']} to {args.out}")
        return
    if args.json:
        print(json.dumps(dashboard, indent=2))
        return
    print(f"{dashboard['name']}  [{dashboard['permissions']}]")
    for page in dashboard["pages"]:
        print(f"  Page: {page['name']}")
        for w in page["widgets"]:
            print(f"    {w['visualization']['id']}: {w.get('title') or '(untitled)'}")
            config = w["rawConfiguration"] if isinstance(w["rawConfiguration"], dict) else {}
            for q in config.get("nrqlQueries") or []:
                print(f"      {squash(q.get('query') or '')}")


def strip_ids(dashboard: dict) -> dict:
    """Remove page and widget ids, which belong to the dashboard they came from."""
    pages = []
    for page in dashboard.get("pages") or []:
        widgets = [{k: v for k, v in w.items() if k != "id"} for w in page.get("widgets") or []]
        pages.append({**{k: v for k, v in page.items() if k != "guid"}, "widgets": widgets})
    return {**dashboard, "pages": pages}


def cmd_create_dashboard(args: argparse.Namespace) -> None:
    dashboard = strip_ids(read_json(args.file))
    if args.name:
        dashboard["name"] = args.name
    dashboard.setdefault("permissions", "PUBLIC_READ_WRITE")
    created = mutate(
        args,
        "dashboardCreate",
        """mutation($account: Int!, $dashboard: DashboardInput!) {
          dashboardCreate(accountId: $account, dashboard: $dashboard) {
            entityResult { guid name } errors { description type } } }""",
        {"account": account_id(args), "dashboard": dashboard},
    )["entityResult"]
    emit_one(args, created, f"Created dashboard {created['name']}: {created['guid']}")


def cmd_update_dashboard(args: argparse.Namespace) -> None:
    updated = mutate(
        args,
        "dashboardUpdate",
        """mutation($guid: EntityGuid!, $dashboard: DashboardInput!) {
          dashboardUpdate(guid: $guid, dashboard: $dashboard) {
            entityResult { guid name } errors { description type } } }""",
        {"guid": args.guid, "dashboard": read_json(args.file)},
    )["entityResult"]
    emit_one(args, updated, f"Updated dashboard {updated['name']}: {updated['guid']}")


def cmd_undelete_dashboard(args: argparse.Namespace) -> None:
    mutate(
        args,
        "dashboardUndelete",
        """mutation($guid: EntityGuid!) {
          dashboardUndelete(guid: $guid) { errors { description type } } }""",
        {"guid": args.guid},
    )
    print(f"Restored dashboard {args.guid}")


# ---------------------------------------------------------------------------
# Synthetics
# ---------------------------------------------------------------------------

PERIODS = {
    "1m": "EVERY_MINUTE", "5m": "EVERY_5_MINUTES", "10m": "EVERY_10_MINUTES",
    "15m": "EVERY_15_MINUTES", "30m": "EVERY_30_MINUTES", "1h": "EVERY_HOUR",
    "6h": "EVERY_6_HOURS", "12h": "EVERY_12_HOURS", "1d": "EVERY_DAY",
}  # fmt: skip


def cmd_monitors(args: argparse.Namespace) -> None:
    query = "domain = 'SYNTH' AND type = 'MONITOR'"
    if args.account:
        query += f" AND accountId = {args.account}"
    fields = """guid name reporting alertSeverity ... on SyntheticMonitorEntityOutline {
      monitorType monitoredUrl period
      monitorSummary { status successRate locationsFailing locationsRunning } }"""
    rows = []
    for m in search_entities(query, fields, None):
        summary = m.pop("monitorSummary", None) or {}
        rows.append({**m, **summary})
    columns = ["name", "monitorType", "status", "successRate", "locationsFailing", "period", "monitoredUrl", "guid"]
    emit(args, rows, columns, "No synthetic monitors.")


def cmd_monitor_results(args: argparse.Namespace) -> None:
    where = [f"monitorName = {nrql_quote(args.name)}"] if args.name else []
    if args.failed:
        where.append("result = 'FAILED'")
    clause = f" WHERE {' AND '.join(where)}" if where else ""
    query = (
        "SELECT timestamp, monitorName, result, locationLabel, duration, error "
        f"FROM SyntheticCheck{clause} SINCE {args.since} LIMIT {args.limit}"
    )
    rows = run_nrql(account_id(args), query).get("results") or []
    columns = ["timestamp", "monitorName", "result", "locationLabel", "duration", "error"]
    emit(args, rows if args.json else flatten_rows(rows), columns, "No check results.")


def cmd_create_monitor(args: argparse.Namespace) -> None:
    monitor: dict[str, Any] = {
        "name": args.name,
        "uri": args.url,
        "period": PERIODS[args.every],
        "status": "DISABLED" if args.disabled else "ENABLED",
        "locations": {"public": args.location},
    }
    advanced: dict[str, Any] = {}
    if args.expect_text:
        advanced["responseValidationText"] = args.expect_text
    if args.verify_tls:
        advanced["useTlsValidation"] = True
    if advanced:
        monitor["advancedOptions"] = advanced
    kind = "Simple"
    if args.browser:
        kind = "SimpleBrowser"
        monitor.update(
            browsers=["CHROME"],
            devices=["DESKTOP"],
            runtime={
                "runtimeType": "CHROME_BROWSER",
                "runtimeTypeVersion": "LATEST",
                "scriptLanguage": "JAVASCRIPT",
            },
        )
    field = f"syntheticsCreate{kind}Monitor"
    created = mutate(
        args,
        field,
        f"""mutation($account: Int!, $monitor: SyntheticsCreate{kind}MonitorInput!) {{
          {field}(accountId: $account, monitor: $monitor) {{
            monitor {{ guid name status }} errors {{ description type }} }} }}""",
        {"account": account_id(args), "monitor": monitor},
    )["monitor"]
    emit_one(args, created, f"Created monitor {created['name']} ({created['status']}): {created['guid']}")


MONITOR_UPDATES = {
    "SIMPLE": "Simple",
    "BROWSER": "SimpleBrowser",
    "SCRIPT_API": "ScriptApi",
    "SCRIPT_BROWSER": "ScriptBrowser",
    "CERT_CHECK": "CertCheck",
    "BROKEN_LINKS": "BrokenLinks",
    "STEP_MONITOR": "Step",
}


def cmd_set_monitor(args: argparse.Namespace) -> None:
    entity = gql(
        """query($guid: EntityGuid!) { actor { entity(guid: $guid) {
          name ... on SyntheticMonitorEntity { monitorType } } } }""",
        {"guid": args.guid},
    )["actor"]["entity"]
    kind = MONITOR_UPDATES.get((entity or {}).get("monitorType") or "")
    if not kind:
        sys.exit(f"{args.guid} is not a monitor type this command can update")
    field = f"syntheticsUpdate{kind}Monitor"
    mutate(
        args,
        field,
        f"""mutation($guid: EntityGuid!, $monitor: SyntheticsUpdate{kind}MonitorInput!) {{
          {field}(guid: $guid, monitor: $monitor) {{ errors {{ description type }} }} }}""",
        {"guid": args.guid, "monitor": {"status": args.status}},
    )
    print(f"Set {entity['name']} to {args.status}")


# ---------------------------------------------------------------------------
# Errors, changes, service levels, keys
# ---------------------------------------------------------------------------


def cmd_error_groups(args: argparse.Namespace) -> None:
    filters: dict[str, Any] = {"accountIds": [account_id(args)]}
    if args.state != "ALL":
        filters["states"] = [args.state]
    guids = [args.entity] if args.entity else None

    def fetch(cursor):
        found = gql(
            """query($cursor: String, $filter: ErrorsInboxErrorGroupSearchFilterInput,
                     $guids: [EntityGuid!], $window: TimeWindowInput) {
              actor { errorsInbox { errorGroups(cursor: $cursor, filter: $filter, entityGuids: $guids,
                                                timeWindow: $window) {
                nextCursor results { id name message state entityGuid url firstSeenAt lastSeenAt
                  occurrences { totalCount } assignment { email } } } } } }""",
            {"cursor": cursor, "filter": filters, "guids": guids, "window": time_window(args.hours)},
        )["actor"]["errorsInbox"]["errorGroups"]
        return found["results"], found["nextCursor"]

    rows = paginate(fetch, args.limit)
    if args.json:
        print(json.dumps(rows, indent=2))
        return
    if not rows:
        print("No error groups.")
    for g in rows:
        count = (g["occurrences"] or {}).get("totalCount")
        print(f"{g['state']}  {g['name']}: {cell(g['message'])}")
        print(f"    id {g['id']}  occurrences {cell(count)}  last seen {when(g['lastSeenAt'])}")


def cmd_set_error_group(args: argparse.Namespace) -> None:
    result = mutate(
        args,
        "errorsInboxUpdateErrorGroupState",
        """mutation($id: ID!, $state: ErrorsInboxErrorGroupState!) {
          errorsInboxUpdateErrorGroupState(id: $id, state: $state) { state } }""",
        {"id": args.id, "state": args.state},
    )
    print(f"{args.id} is now {result['state']}")


def cmd_changes(args: argparse.Namespace) -> None:
    rows = gql(
        """query($filter: ChangeTrackingChangeTrackingSearchFilter) {
          actor { changeTracking { changeTrackingSearch(filter: $filter) { changeEvents {
            changeTrackingId timestamp category type user shortDescription description
            recordedEntity { name guid }
            ... on ChangeTrackingDeploymentEvent { version commit deepLink }
          } } } } }""",
        {
            "filter": {
                "accountIds": [account_id(args)],
                "limit": args.limit,
                "timeWindow": time_window(args.hours),
            }
        },
    )["actor"]["changeTracking"]["changeTrackingSearch"]["changeEvents"]
    if args.json:
        print(json.dumps(rows, indent=2))
        return
    if not rows:
        print(f"No changes recorded in the last {args.hours:g}h.")
    for c in rows:
        version = f" {c['version']}" if c.get("version") else ""
        note = c["shortDescription"] or c["description"] or ""
        print(
            f"{when(c['timestamp'])}  {c['category']}/{c['type']}{version}  "
            f"{c['recordedEntity']['name']}  {c['user'] or '-'}  {cell(note)}"
        )


def cmd_create_change(args: argparse.Namespace) -> None:
    event: dict[str, Any] = {
        "categoryAndTypeData": {"kind": {"category": args.category, "type": args.type}},
        "entitySearch": {"query": f"id = {nrql_quote(args.guid)}"},
    }
    details = {"version": args.version, "commit": args.commit, "changelog": args.changelog, "deepLink": args.link}
    details = {k: v for k, v in details.items() if v}
    if args.category.lower() == "deployment":
        if not args.version:
            sys.exit("A Deployment change needs --version")
        event["categoryAndTypeData"]["categoryFields"] = {"deployment": details}
    elif details:
        sys.exit("--version, --commit, --changelog and --link only apply to --category Deployment")
    for key, value in (("description", args.description), ("user", args.user), ("groupId", args.group)):
        if value:
            event[key] = value
    result = mutate(
        args,
        "changeTrackingCreateEvent",
        """mutation($event: ChangeTrackingCreateEventInput!, $rules: ChangeTrackingDataHandlingRules) {
          changeTrackingCreateEvent(changeTrackingEvent: $event, dataHandlingRules: $rules) {
            messages changeTrackingEvent { changeTrackingId timestamp } } }""",
        {
            "event": event,
            "rules": {"validationFlags": ["ALLOW_CUSTOM_CATEGORY_OR_TYPE"]} if args.custom else None,
        },
    )
    for message in result["messages"] or []:
        print(f"note: {message}", file=sys.stderr)
    created = result["changeTrackingEvent"]
    if not created:
        sys.exit("The change was not recorded")
    emit_one(args, created, f"Recorded change {created['changeTrackingId']} at {when(created['timestamp'])}")


def cmd_service_levels(args: argparse.Namespace) -> None:
    entity = gql(
        """query($guid: EntityGuid!) { actor { entity(guid: $guid) { accountId serviceLevel { indicators {
          id guid name description resultQueries { indicator { nrql } }
          objectives { target timeWindow { rolling { count unit } } }
        } } } } }""",
        {"guid": args.guid},
    )["actor"]["entity"]
    if not entity:
        sys.exit(f"No entity with GUID {args.guid}")
    rows = []
    for sli in (entity["serviceLevel"] or {}).get("indicators") or []:
        for objective in sli["objectives"] or [{}]:
            rolling = (objective.get("timeWindow") or {}).get("rolling") or {}
            rows.append(
                {
                    "name": sli["name"],
                    "target": objective.get("target"),
                    "window": f"{rolling.get('count')} {rolling.get('unit')}" if rolling else None,
                    "guid": sli["guid"],
                    "nrql": ((sli["resultQueries"] or {}).get("indicator") or {}).get("nrql"),
                }
            )
    emit(args, rows, ["name", "target", "window", "guid"], "No service levels on this entity.")


def cmd_keys(args: argparse.Namespace) -> None:
    acct = account_id(args)

    # Only the obfuscated form is requested, so full keys never reach a transcript.
    def fetch(cursor):
        found = gql(
            """query($account: Int!, $cursor: String) { actor { apiAccess {
              keySearch(cursor: $cursor, query: { types: [INGEST, USER], scope: { accountIds: [$account] } }) {
                nextCursor keys { id name type notes createdAt obfuscatedKey
                  ... on ApiAccessIngestKey { ingestType } } } } } }""",
            {"account": acct, "cursor": cursor},
        )["actor"]["apiAccess"]["keySearch"]
        return found["keys"], found["nextCursor"]

    rows = [{**k, "kind": k.get("ingestType") or k["type"]} for k in paginate(fetch)]
    emit(args, rows, ["name", "kind", "obfuscatedKey", "id"], "No keys visible.")


# ---------------------------------------------------------------------------
# Deletes
# ---------------------------------------------------------------------------

# command -> (noun, mutation field, argument declarations, call arguments, selection)
_ACCT = "$account: Int!, $id: ID!"
DELETES = {
    "delete-policy": ("policy", "alertsPolicyDelete", _ACCT, "accountId: $account, id: $id", "id"),
    "delete-condition": ("condition", "alertsConditionDelete", _ACCT, "accountId: $account, id: $id", "id"),
    "delete-muting-rule": ("muting rule", "alertsMutingRuleDelete", _ACCT, "accountId: $account, id: $id", "id"),
    "delete-destination": (
        "destination", "aiNotificationsDeleteDestination", _ACCT,
        "accountId: $account, destinationId: $id", "ids error { description details type }",
    ),
    "delete-channel": (
        "channel", "aiNotificationsDeleteChannel", _ACCT,
        "accountId: $account, channelId: $id", "ids error { description details type }",
    ),
    "delete-workflow": (
        "workflow", "aiWorkflowsDeleteWorkflow", _ACCT,
        "accountId: $account, id: $id, deleteChannels: false", "id errors { description type }",
    ),
    "delete-dashboard": (
        "dashboard", "dashboardDelete", "$id: EntityGuid!", "guid: $id", "status errors { description type }",
    ),
    "delete-monitor": ("monitor", "syntheticsDeleteMonitor", "$id: EntityGuid!", "guid: $id", "deletedGuid"),
}  # fmt: skip


def cmd_delete(args: argparse.Namespace) -> None:
    noun, field, params, call, selection = DELETES[args.command]
    if not args.yes and not args.dry_run:
        sys.exit(f"Refusing to delete {noun} {args.id} without --yes")
    variables: dict[str, Any] = {"id": args.id}
    if "$account" in params:
        variables["account"] = account_id(args)
    mutate(args, field, f"mutation({params}) {{ {field}({call}) {{ {selection} }} }}", variables)
    print(f"Deleted {noun} {args.id}")


# ---------------------------------------------------------------------------
# Ingest (license key)
# ---------------------------------------------------------------------------


def typed(value: str) -> Any:
    """Turn a flag value into a number when it is one, so NRQL can do maths on it."""
    if re.fullmatch(r"-?(0|[1-9]\d{0,14})", value):
        return int(value)
    if re.fullmatch(r"-?\d+\.\d+", value):
        return float(value)
    return value


def ingest(args: argparse.Namespace, kind: str, payload: Any) -> None:
    url = endpoint(kind)
    if "{account}" in url:
        url = url.format(account=account_id(args))
    if args.dry_run:
        print(json.dumps({"url": url, "payload": payload}, indent=2))
        return
    key = require_env("NEW_RELIC_LICENSE_KEY", "ingest needs a license key, not a user key")
    response = http_post(url, key, payload, retry_5xx=False)
    reference = response.get("requestId") or response.get("uuid") or "no request id returned"
    print(f"Accepted by the {kind} API ({reference}). Bad data is dropped later; check with:")
    print('  nrql "SELECT * FROM NrIntegrationError SINCE 10 minutes ago"')


def cmd_send_event(args: argparse.Namespace) -> None:
    if args.file:
        payload = read_json(args.file)
        payload = payload if isinstance(payload, list) else [payload]
    elif args.event_type:
        attributes = {k: typed(v) for k, v in parse_pairs(args.attr, "--attr")}
        payload = [{"eventType": args.event_type, **attributes}]
    else:
        sys.exit("Pass an event type, or --file with events")
    ingest(args, "event", payload)


def cmd_send_metric(args: argparse.Namespace) -> None:
    metric: dict[str, Any] = {
        "name": args.name,
        "type": args.type,
        "value": args.value,
        "timestamp": int(time.time() * 1000),
        "attributes": {k: typed(v) for k, v in parse_pairs(args.attr, "--attr")},
    }
    if args.type == "count":
        metric["interval.ms"] = args.interval_ms
    ingest(args, "metric", [{"metrics": [metric]}])


def cmd_send_log(args: argparse.Namespace) -> None:
    attributes = {k: typed(v) for k, v in parse_pairs(args.attr, "--attr")}
    if args.level:
        attributes["level"] = args.level
    entry = {"timestamp": int(time.time() * 1000), "message": args.message, "attributes": attributes}
    ingest(args, "log", [{"logs": [entry]}])


# ---------------------------------------------------------------------------
# Escape hatches
# ---------------------------------------------------------------------------


def cmd_gql(args: argparse.Namespace) -> None:
    query = sys.stdin.read() if args.document == "-" else args.document
    try:
        variables = json.loads(args.variables) if args.variables else {}
    except json.JSONDecodeError as e:
        sys.exit(f"--variables is not valid JSON: {e}")
    if args.dry_run:
        print(json.dumps({"query": squash(query), "variables": variables}, indent=2))
        return
    if is_mutation(query) and not args.write:
        sys.exit("This document is a mutation, or not clearly read-only. Re-run with --write to execute it.")
    response = gql_raw(query, variables)
    print(json.dumps(response, indent=2))
    if response.get("errors"):
        sys.exit(1)


def type_name(t: dict) -> str:
    if t["kind"] == "NON_NULL":
        return type_name(t["ofType"]) + "!"
    if t["kind"] == "LIST":
        return f"[{type_name(t['ofType'])}]"
    return t["name"]


TYPE_REF = "kind name ofType { kind name ofType { kind name ofType { kind name } } }"


def cmd_schema(args: argparse.Namespace) -> None:
    if args.search:
        data = gql(
            """{ __schema { mutationType { name fields { name description } }
                 types { name description } } }"""
        )["__schema"]
        needle = args.search.lower()
        for m in data["mutationType"]["fields"]:
            if needle in m["name"].lower():
                print(f"mutation {m['name']}: {first_line(m['description'])}")
        for t in data["types"]:
            if needle in t["name"].lower():
                print(f"type {t['name']}: {first_line(t['description'])}")
        return
    if not args.name:
        sys.exit("Pass a type or mutation name, or --search TEXT")
    fields = f"""name description isDeprecated deprecationReason
      args {{ name type {{ {TYPE_REF} }} }} type {{ {TYPE_REF} }}"""
    data = gql(
        f"""query($name: String!) {{ __type(name: $name) {{ name kind description
          fields(includeDeprecated: true) {{ {fields} }}
          inputFields {{ name description type {{ {TYPE_REF} }} }}
          enumValues {{ name description }} possibleTypes {{ name }} }} }}""",
        {"name": args.name},
    )["__type"]
    if not data:
        mutations = gql(f"{{ __schema {{ mutationType {{ fields(includeDeprecated: true) {{ {fields} }} }} }} }}")
        matches = [m for m in mutations["__schema"]["mutationType"]["fields"] if m["name"] == args.name]
        if not matches:
            sys.exit(f"No type or mutation named {args.name}. Try: schema --search {args.name}")
        data = {"name": "mutation", "kind": "FIELD", "description": None, "fields": matches}
    if args.json:
        print(json.dumps(data, indent=2))
        return
    print(f"{data['kind']} {data['name']}  {first_line(data['description'])}".rstrip())
    for f in data.get("fields") or []:
        params = ", ".join(f"{a['name']}: {type_name(a['type'])}" for a in f["args"])
        old = f"  DEPRECATED: {first_line(f['deprecationReason'])}" if f["isDeprecated"] else ""
        print(f"  {f['name']}{f'({params})' if params else ''}: {type_name(f['type'])}{old}")
    for f in data.get("inputFields") or []:
        print(f"  {f['name']}: {type_name(f['type'])}  {first_line(f['description'])}".rstrip())
    for v in data.get("enumValues") or []:
        print(f"  {v['name']}  {first_line(v['description'])}".rstrip())
    for p in data.get("possibleTypes") or []:
        print(f"  implemented by {p['name']}")


def first_line(text: str | None) -> str:
    return (text or "").strip().split("\n")[0]


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------


def add_condition_flags(p: argparse.ArgumentParser, creating: bool) -> None:
    """Flags shared by create-condition and update-condition.

    Creation fills in defaults. Updates leave everything unset, because any
    value sent would overwrite what is there.
    """

    def default(value):
        return value if creating else None

    p.add_argument("--name", required=creating)
    p.add_argument("--query", required=creating, help="NRQL without SINCE, UNTIL or TIMESERIES")
    p.add_argument("--critical", type=float, metavar="THRESHOLD")
    p.add_argument("--warning", type=float, metavar="THRESHOLD")
    p.add_argument(
        "--operator",
        default=default("ABOVE"),
        choices=["ABOVE", "ABOVE_OR_EQUALS", "BELOW", "BELOW_OR_EQUALS", "EQUALS", "NOT_EQUALS"],
    )
    p.add_argument("--duration", type=int, default=default(300), help="seconds past the threshold")
    p.add_argument("--occurrences", default=default("ALL"), choices=["ALL", "AT_LEAST_ONCE"])
    p.add_argument("--window", type=int, default=default(60), help="aggregation window, seconds")
    p.add_argument("--method", default=default("EVENT_FLOW"), choices=["EVENT_FLOW", "EVENT_TIMER", "CADENCE"])
    p.add_argument("--delay", type=int, default=default(120), help="aggregation delay (timer for EVENT_TIMER), seconds")
    p.add_argument("--fill", help="fill gaps with NONE, LAST_VALUE or a number")
    p.add_argument("--signal-lost-after", type=int, metavar="SECONDS")
    p.add_argument("--signal-lost-action", choices=["open", "close", "none"], default="none")
    p.add_argument("--violation-time-limit", type=int, metavar="SECONDS", default=default(259200))
    p.add_argument("--description")
    p.add_argument("--runbook-url")


def show_defaults(p: argparse.ArgumentParser) -> None:
    """Append each option's default to its --help text."""
    for action in p._actions:
        if action.option_strings and action.default not in (None, False, argparse.SUPPRESS):
            if "default" not in (action.help or ""):
                action.help = f"{action.help or ''} (default: {action.default})".strip()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="newrelic.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--account", type=int, help="account ID (default: $NEW_RELIC_ACCOUNT_ID or auto)")
    common.add_argument("--json", action="store_true", help="print JSON")
    write = argparse.ArgumentParser(add_help=False)
    write.add_argument("--dry-run", action="store_true", help="print the request without sending it")
    sub = parser.add_subparsers(dest="command", required=True, metavar="command")

    def add(name, func, help_text, writes=False):
        p = sub.add_parser(name, help=help_text, parents=[common, write] if writes else [common])
        p.set_defaults(func=func)
        return p

    # Account and NRQL
    add("whoami", cmd_whoami, "user, organization and accounts the key can see")
    p = add("nrql", cmd_nrql, "run an NRQL query")
    p.add_argument("query", help="NRQL, or - for stdin")
    p.add_argument("--timeout", type=int, help="seconds (server default is 5)")
    p.add_argument("--async", dest="use_async", action="store_true", help="poll until a slow query finishes")
    p.add_argument("--csv", action="store_true")
    p = add("event-types", cmd_event_types, "event types that have data")
    p.add_argument("--since", default="1 day ago")
    p = add("attributes", cmd_attributes, "attributes of one event type")
    p.add_argument("event_type")
    p.add_argument("--since", default="1 day ago")
    p = add("logs", cmd_logs, "search logs")
    p.add_argument("contains", nargs="?", help="text the message contains")
    p.add_argument("--level", help="comma-separated levels, matched exactly")
    p.add_argument("--where", help="extra NRQL condition")
    p.add_argument("--since", default="1 hour ago")
    p.add_argument("--limit", type=int, default=50)
    add("usage", cmd_usage, "month-to-date usage and billing metrics")
    p = add("audit", cmd_audit, "configuration changes made in New Relic")
    p.add_argument("--since", default="7 days ago")
    p.add_argument("--limit", type=int, default=50)

    # Entities
    p = add("entities", cmd_entities, "search entities (services, hosts, dashboards, ...)")
    p.add_argument("--name", help="case-insensitive substring")
    p.add_argument("--domain", help="APM, INFRA, BROWSER, SYNTH, EXT, VIZ, AIOPS, ...")
    p.add_argument("--type", help="APPLICATION, HOST, SERVICE, MONITOR, DASHBOARD, ...")
    p.add_argument("--tag", action="append", metavar="KEY=VALUE")
    p.add_argument("--severity", choices=["CRITICAL", "WARNING", "NOT_ALERTING", "NOT_CONFIGURED"])
    p.add_argument("--not-reporting", action="store_true")
    p.add_argument("--query", help="raw entity search query; replaces the filters above")
    p.add_argument("--count", action="store_true", help="counts by domain and type")
    p.add_argument("--limit", type=int, default=200)
    p = add("entity", cmd_entity, "one entity: tags, recent alerts, golden metrics")
    p.add_argument("guid")
    p = add("golden-metrics", cmd_golden_metrics, "current golden metric values for an entity")
    p.add_argument("guid")
    p.add_argument("--since", default="30 minutes ago")
    p = add("related", cmd_related, "entities connected to this one")
    p.add_argument("guid")
    p.add_argument("--direction", choices=["BOTH", "INBOUND", "OUTBOUND"], default="BOTH")
    p.add_argument("--limit", type=int, default=200)
    p = add("tag", cmd_tag, "add tags to an entity", writes=True)
    p.add_argument("guid")
    p.add_argument("tags", nargs="+", metavar="KEY=VALUE")
    p = add("untag", cmd_untag, "remove tag keys, with all their values", writes=True)
    p.add_argument("guid")
    p.add_argument("keys", nargs="+", metavar="KEY")
    p = add("trace", cmd_trace, "one distributed trace as a span tree")
    p.add_argument("trace_id")

    # Alerts
    preferences = ["PER_POLICY", "PER_CONDITION", "PER_CONDITION_AND_TARGET"]
    p = add("policies", cmd_policies, "alert policies")
    p.add_argument("--name", help="substring")
    p = add("create-policy", cmd_create_policy, "create an alert policy", writes=True)
    p.add_argument("--name", required=True)
    p.add_argument("--incident-preference", choices=preferences, default="PER_CONDITION_AND_TARGET")
    p = add("update-policy", cmd_update_policy, "rename a policy or change its grouping", writes=True)
    p.add_argument("id")
    p.add_argument("--name")
    p.add_argument("--incident-preference", choices=preferences)
    p = add("conditions", cmd_conditions, "NRQL alert conditions")
    p.add_argument("--policy", metavar="ID")
    p.add_argument("--name", help="substring")
    p = add("create-condition", cmd_create_condition, "create a static or baseline condition", writes=True)
    p.add_argument("--policy", required=True, metavar="ID")
    p.add_argument("--baseline", choices=["UPPER_ONLY", "LOWER_ONLY", "UPPER_AND_LOWER"],
                   help="alert on deviation; thresholds become standard deviations")  # fmt: skip
    p.add_argument("--disabled", action="store_true")
    add_condition_flags(p, creating=True)
    p = add("update-condition", cmd_update_condition, "change only the fields passed", writes=True)
    p.add_argument("id")
    group = p.add_mutually_exclusive_group()
    group.add_argument("--enable", dest="enabled", action="store_const", const=True)
    group.add_argument("--disable", dest="enabled", action="store_const", const=False)
    add_condition_flags(p, creating=False)
    p = add("issues", cmd_issues, "alert issues (open ones by default)")
    p.add_argument("--state", choices=["OPEN", "CREATED", "ACTIVATED", "DEACTIVATED", "CLOSED", "ALL"], default="OPEN")
    p.add_argument("--priority", choices=["CRITICAL", "HIGH", "MEDIUM", "LOW"])
    p.add_argument("--entity", metavar="GUID")
    p.add_argument("--hours", type=float, default=72)
    p.add_argument("--limit", type=int, default=100)
    for name in ISSUE_ACTIONS:
        p = add(name, cmd_issue_action, f"{name.split('-')[0]} an issue", writes=True)
        p.add_argument("id")
    add("muting-rules", cmd_muting_rules, "muting rules")
    p = add("create-muting-rule", cmd_create_muting_rule, "mute matching alerts", writes=True)
    p.add_argument("--name", required=True)
    p.add_argument("--match", action="append", required=True, metavar="'ATTR OP VALUE'",
                   help="e.g. 'policyId EQUALS 123' or 'conditionName IN a,b'; repeatable")  # fmt: skip
    p.add_argument("--join", choices=["AND", "OR"], default="AND")
    p.add_argument("--description")
    p.add_argument("--start", type=naive_datetime, help="local time, e.g. 2026-01-31T22:00:00")
    p.add_argument("--end", type=naive_datetime)
    p.add_argument("--timezone", default="UTC", help="e.g. America/Toronto")
    p.add_argument("--disabled", action="store_true")

    # Notifications
    add("destinations", cmd_destinations, "notification destinations")
    add("channels", cmd_channels, "notification channels")
    add("workflows", cmd_workflows, "notification workflows")
    p = add("create-destination", cmd_create_destination, "create an email or webhook destination", writes=True)
    p.add_argument("--type", choices=["EMAIL", "WEBHOOK"], required=True)
    p.add_argument("--name", required=True)
    p.add_argument("--target", required=True, help="email address or webhook URL")
    p = add("create-channel", cmd_create_channel, "create a channel for a destination", writes=True)
    p.add_argument("--type", required=True, help="EMAIL, WEBHOOK, SLACK, ...")
    p.add_argument("--name", required=True)
    p.add_argument("--destination", required=True, metavar="ID")
    p.add_argument("--property", action="append", metavar="KEY=VALUE")
    p = add("create-workflow", cmd_create_workflow, "send matching issues to channels", writes=True)
    p.add_argument("--name", required=True)
    p.add_argument("--channel", action="append", required=True, metavar="ID")
    p.add_argument("--policy", action="append", metavar="ID")
    p.add_argument("--priority", action="append", choices=["CRITICAL", "HIGH", "MEDIUM", "LOW"])
    p.add_argument("--all-issues", action="store_true")
    p.add_argument("--disabled", action="store_true")

    # Dashboards
    p = add("dashboards", cmd_dashboards, "list dashboards")
    p.add_argument("--name", help="substring")
    p = add("get-dashboard", cmd_get_dashboard, "show or export a dashboard")
    p.add_argument("guid")
    p.add_argument("--out", metavar="FILE", help="write JSON that create/update-dashboard accept")
    p = add("create-dashboard", cmd_create_dashboard, "create a dashboard from JSON", writes=True)
    p.add_argument("--file", required=True, help="JSON file, or - for stdin")
    p.add_argument("--name", help="override the name in the file")
    p = add("update-dashboard", cmd_update_dashboard, "replace a whole dashboard from JSON", writes=True)
    p.add_argument("guid")
    p.add_argument("--file", required=True, help="full JSON; anything missing from it is removed")
    p = add("undelete-dashboard", cmd_undelete_dashboard, "restore a deleted dashboard", writes=True)
    p.add_argument("guid")

    # Synthetics
    add("monitors", cmd_monitors, "synthetic monitors and their status")
    p = add("monitor-results", cmd_monitor_results, "recent synthetic check results")
    p.add_argument("--name", help="exact monitor name")
    p.add_argument("--failed", action="store_true")
    p.add_argument("--since", default="1 day ago")
    p.add_argument("--limit", type=int, default=50)
    p = add("create-monitor", cmd_create_monitor, "create a ping or simple browser monitor", writes=True)
    p.add_argument("--name", required=True)
    p.add_argument("--url", required=True)
    p.add_argument("--every", choices=list(PERIODS), default="15m")
    p.add_argument("--location", action="append", required=True, help="e.g. US_EAST_1; repeatable")
    p.add_argument("--browser", action="store_true", help="load the page in Chrome instead of pinging")
    p.add_argument("--expect-text", help="fail unless the response contains this")
    p.add_argument("--verify-tls", action="store_true")
    p.add_argument("--disabled", action="store_true")
    p = add("set-monitor", cmd_set_monitor, "enable or disable a monitor", writes=True)
    p.add_argument("guid")
    p.add_argument("status", choices=["ENABLED", "DISABLED"])

    # Errors, changes, service levels, keys
    p = add("error-groups", cmd_error_groups, "Errors Inbox groups")
    p.add_argument("--state", choices=["UNRESOLVED", "RESOLVED", "IGNORED", "ALL"], default="UNRESOLVED")
    p.add_argument("--entity", metavar="GUID")
    p.add_argument("--hours", type=float, default=168)
    p.add_argument("--limit", type=int, default=50)
    p = add("set-error-group", cmd_set_error_group, "resolve, ignore or reopen an error group", writes=True)
    p.add_argument("id")
    p.add_argument("state", choices=["UNRESOLVED", "RESOLVED", "IGNORED"])
    p = add("changes", cmd_changes, "deployments and other tracked changes")
    p.add_argument("--hours", type=float, default=168)
    p.add_argument("--limit", type=int, default=50)
    p = add("create-change", cmd_create_change, "record a deployment or other change", writes=True)
    p.add_argument("guid", help="entity the change applies to")
    p.add_argument("--category", default="Deployment")
    p.add_argument("--type", default="Basic")
    p.add_argument("--version", help="required for Deployment")
    p.add_argument("--commit")
    p.add_argument("--changelog")
    p.add_argument("--link")
    p.add_argument("--description")
    p.add_argument("--user")
    p.add_argument("--group", help="ID linking related changes")
    p.add_argument("--custom", action="store_true", help="allow a category or type New Relic does not define")
    p = add("service-levels", cmd_service_levels, "service levels defined on an entity")
    p.add_argument("guid")
    add("keys", cmd_keys, "API keys, obfuscated")

    for name, (noun, *_rest) in DELETES.items():
        p = add(name, cmd_delete, f"delete a {noun}", writes=True)
        p.add_argument("id")
        p.add_argument("--yes", action="store_true", help="confirm the delete")

    # Ingest
    p = add("send-event", cmd_send_event, "send a custom event (license key)", writes=True)
    p.add_argument("event_type", nargs="?")
    p.add_argument("--attr", action="append", metavar="KEY=VALUE")
    p.add_argument("--file", help="JSON event or array of events, or - for stdin")
    p = add("send-metric", cmd_send_metric, "send one metric point (license key)", writes=True)
    p.add_argument("name")
    p.add_argument("value", type=float)
    p.add_argument("--type", choices=["gauge", "count"], default="gauge")
    p.add_argument("--interval-ms", type=int, default=60000, help="period a count covers")
    p.add_argument("--attr", action="append", metavar="KEY=VALUE")
    p = add("send-log", cmd_send_log, "send one log line (license key)", writes=True)
    p.add_argument("message")
    p.add_argument("--level")
    p.add_argument("--attr", action="append", metavar="KEY=VALUE")

    # Escape hatches
    p = add("gql", cmd_gql, "run any NerdGraph document", writes=True)
    p.add_argument("document", help="GraphQL, or - for stdin")
    p.add_argument("--variables", help="JSON object")
    p.add_argument("--write", action="store_true", help="required to run a mutation")
    p = add("schema", cmd_schema, "describe a type or mutation, or search names")
    p.add_argument("name", nargs="?")
    p.add_argument("--search", metavar="TEXT")

    for command in sub.choices.values():
        show_defaults(command)
    return parser


def main() -> None:
    args = build_parser().parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
