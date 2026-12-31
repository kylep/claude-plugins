# pai-plugins

Pericak AI — public marketplace of Claude Code plugins by [Kyle Pericak](https://kyle.pericak.com).

## Install

```text
/plugin marketplace add kylep/claude-plugins
/plugin install pai-workflows@pai-plugins
/plugin install pai-tools@pai-plugins
/plugin install kytrade@pai-plugins
/plugin install peloton@pai-plugins
```

Refresh after I push: `/plugin marketplace update pai-plugins`.

## pai-workflows

- **writing-prds**: interview-driven PRD generation from a vague idea
- **writing-design-docs**: PRD → architecture doc with dependency-ordered task breakdown
- **grounded-retrieval-answering**: confidence-tiered answers from repo evidence (auto-interview companion)
- **gathering-sourced-facts**: structured research brief with sources and confidence levels
- **synthesizing-research**: compare/contrast multiple research reports into shared/unique/contradiction
- **ingesting-external-research**: validate claims, ADOPT/ADAPT/SKIP triage with self-review
- **auditing-for-confidential-data**: pre-publish content audit (auth'd-data leaks, OWASP LLM 01/05/06)

## game-dev-tools

- **create-stellaris-mod**: build-from-vanilla / regex-transform / symlink-deploy / preflight workflow for Stellaris gameplay mods, with the bug-museum (sentinel separation, real-PNG thumbnails, BOM, launcher cache) baked in

## kytrade

- **operating-kytrade**: bootstrap, health/staleness checks, incremental price pulls, S&P 500 membership reconciliation for the [kytrade toolkit](https://github.com/kylep/multi/tree/main/apps/kytrade)
- **analyzing-market-data**: market questions from kytrade's stored data — performance, comparisons, movers, sectors, 52-week screeners, volatility

## peloton

- **sideloading-peloton-apps**: wireless-ADB sideloading on a Peloton tablet (connect, launcher, Aurora Store, APK install) plus `diagnose`/`unblock` for the post-reboot membership gate that force-stops third-party apps

## pai-tools

- **openrouter-usage**: OpenRouter API spend, credit balance, model pricing
- **google-news**: gnews.io search + headlines with prompt-injection sanitization
- **bitwarden-vault**: `bw` CLI wrapper — list, get, create, edit, generate
- **macos-desktop-control**: macOS `screencapture` + `cliclick`
- **discord**: Discord REST API v10 — send/read/edit/delete messages, reactions, threads, embeds
- **openobserve**: SQL log queries, error summaries, stream/alert listings
- **google-search-console**: search analytics, URL inspection, sitemap management (OAuth)
- **ga4-analytics**: Google Analytics 4 historical and realtime reports (service account)
- **linear**: Linear GraphQL — list/get/create/update issues, comments, teams, projects
- **strava**: Strava API v3 (read-only) — athlete/activities/clubs/gear/routes/segments/streams, auto-refreshing OAuth
- **new-relic**: New Relic NerdGraph — NRQL, logs, entities, alerts, notifications, dashboards, synthetics, change tracking, plus event/metric/log ingest
- **nextdns**: NextDNS — query logs, analytics, monthly quota, allow and deny lists, blocklists, app and category blocking, settings, rewrites
- **cc-usage**: Claude Code spend and tokens from local session logs, with LiteLLM pricing

## Codex skills

[Codex skills](codex/README.md) are kept under `codex/skills/`, separately from the Claude plugin marketplace. Currently includes `factorio-inspect` for headless map inspection, production tracing, and verified scenario edits.

## Layout

```
.claude-plugin/marketplace.json
plugins/
├── pai-workflows/
│   ├── .claude-plugin/plugin.json
│   ├── README.md
│   └── skills/<name>/SKILL.md
└── pai-tools/
    ├── .claude-plugin/plugin.json
    ├── README.md
    └── skills/<name>/
        ├── SKILL.md
        └── scripts/<name>.py
```

New plugins drop into `plugins/<name>/` with their own `.claude-plugin/plugin.json` and `skills/` directory, then get an entry in `.claude-plugin/marketplace.json` with `"source": "./plugins/<name>"`.

## License

MIT — see [LICENSE](LICENSE).
