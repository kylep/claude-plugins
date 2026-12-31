---
name: nextdns
description: Use when working with NextDNS from a Claude Code session - finding out why a site or app is blocked, reading DNS query logs or analytics, checking the monthly query quota, changing the allowlist or denylist, blocklists, blocked apps and categories, security, privacy, parental control or logging settings, DNS rewrites, or profiles. Also when a hostname unexpectedly resolves to 0.0.0.0 behind NextDNS, and for NextDNS API questions. Stdlib-only Python; needs NEXTDNS_API_KEY.
---

# NextDNS

`scripts/nextdns.py` wraps the [NextDNS API](https://docs.nextdns.io/api-reference/quickstart). Common jobs have commands. `api` reaches everything else.

## Setup

| Variable | Needed for |
|---|---|
| `NEXTDNS_API_KEY` | Everything. At the bottom of https://my.nextdns.io/account |
| `NEXTDNS_PROFILE` | Optional profile ID or name. Needed only when the key sees several |

Never print the key. Output hides the linked-IP token, which lets anyone repoint a profile.

## Invoke

Use the script inside this skill's own directory:

```bash
ND="<this skill's base directory>/scripts/nextdns.py"
python3 "$ND" usage
python3 "$ND" logs example.com --status blocked --from -6h
python3 "$ND" <command> --help
```

Options go after the command. All commands take `--profile` and `--json`.

## Commands

| Area | Read | Write |
|---|---|---|
| Account | `profiles` `usage` | |
| Activity | `logs` `top` `stats` | `clear-logs` |
| Configuration | `show [section]` | `set SECTION key=value` |
| Domains | `allow list` `deny list` | `allow` or `deny` + `add` `remove` `pause` `resume` |
| Blocklists, native device trackers | `blocklists` or `natives` + `list` `catalog` | same + `add` `remove` |
| Apps, content categories | `services` or `categories` + `list` `catalog` | same + `add` `remove` |
| Custom answers | `rewrites list` | `rewrites add` `rewrites remove` |
| Anything else | `api GET /path` | `api METHOD /path --data JSON --write` |

`stats` takes one of `status` `reasons` `devices` `ips` `protocols` `ip-versions` `encryption` `query-types` `dnssec` `countries` `companies`. `--interval 1h` gives counts over time.

`list` is what the profile uses. `catalog` is what can be added, and takes text to filter by.

## Why is something blocked?

```bash
python3 "$ND" logs example.com --status blocked     # last column is the reason
python3 "$ND" top --status blocked --from -1d       # everything blocked today
python3 "$ND" allow add example.com                 # fix it, subdomains included
```

An app often breaks because of a different hostname than its own. If its name shows nothing, list everything blocked for that device with `--device NAME` around the time it failed. Allow the narrowest name that fixes it. Devices can keep the old answer for a few minutes.

`logs` groups repeats, so count with `stats`, `top` or `logs --raw`. For blocked counts per device, run `stats status --device NAME` for each name in `stats devices`.

A `default` status means the query resolved normally. `allowed` means an explicit allow. A name covered by the allowlist can still be logged as `default`.

## Writing safely

- These settings apply to every device on the profile at once. Make the change the user asked for, and suggest any others.
- Every write takes `--dry-run`, which prints the request and sends nothing.
- Every delete needs `--yes`. Cleared logs and deleted profiles cannot be restored.
- Before a large change, save the configuration: `show > backup.json`. It cannot be sent back whole, but it records every value.
- The allowlist beats the denylist and the blocklists.
- `deny add` with a bare ending such as `zip` blocks that whole top-level domain.
- Changing `settings/logs` `location` hides existing logs. A shorter `retention` drops older ones.

Examples:

```bash
python3 "$ND" set security nrd=true
python3 "$ND" set settings/logs drop.ip=true retention=604800
```

`retention` is in seconds, and only these work: 3600, 21600, 86400, 604800 (7 days), 2592000 (30 days), 7776000 (90 days), 15552000, 31536000, 63072000. `drop.ip` affects new entries only.

## Recreation time

Services and categories added with `--recreation` are blocked except during the profile's weekly schedule. To change the flag later, remove the entry and add it again.

```bash
python3 "$ND" services add tiktok --recreation
python3 "$ND" set parentalControl recreation.timezone=America/Toronto \
  recreation.times.saturday.start=09:00:00 recreation.times.saturday.end=12:00:00
```

Times are local, in half-hour steps. `00:00:00` as an end means midnight that night. The schedule is replaced whole, so include every day that should have one. Read the current one with `show parentalControl`.

## API traps

| Trap | Detail |
|---|---|
| Failure with `200 OK` | A declined change returns `200` and an `errors` array, e.g. `duplicate`. The script exits 1 |
| Lists are replaced | `PATCH` or `PUT` with a list drops every entry left out. Use the add and remove commands |
| Time units | `-5m` is minutes, `-5M` is months. Without `--from`, results cover all retained history |
| Default log view | Groups repeats within 5 seconds and shows only A, AAAA and HTTPS. `--raw` shows everything |
| Quota | The free plan covers 300,000 queries a month, then keeps answering without filtering. `usage` counts logged queries only |
| Rate limit | 300 reads and 60 writes a minute per profile. The script waits and retries |
| Devices behind a forwarder | A router or DNS server forwarding to NextDNS appears as one device |

The API is in beta. If a call fails unexpectedly, check https://docs.nextdns.io/llms.txt.
