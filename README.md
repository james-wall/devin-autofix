# Autonomous Remediation Pipeline

**Dependency vulnerabilities get found automatically. Then they sit.**

Every engineering org runs scanners. Dependabot, Snyk, `pip-audit`, Trivy — the
finding side of security is a solved problem. What isn't solved is the part
after: someone has to read the advisory, work out whether the vulnerable code
path is even reachable, find every manifest and lockfile that pins the package,
pick a version that doesn't break anything, and verify it. That's 30–90 minutes
of unglamorous work per finding, and it competes with roadmap work every sprint.
So the queue grows.

This pipeline closes that loop. A scheduled scan files issues; labelling an
issue dispatches a Devin session; Devin investigates, patches, verifies, and
opens a PR; the pipeline tracks every attempt and reports on whether the whole
thing is actually working.

Target repo for this build: [`apache/superset`](https://github.com/apache/superset)
(a fork), chosen because it's genuinely large — ~500 pinned Python dependencies
across several manifests plus a separate frontend tree, which is exactly the
situation where manual remediation stops scaling.

---

## Results from a real run

Against [`james-wall/superset`](https://github.com/james-wall/superset), 2026-08-15:

| | |
|---|---|
| Pinned dependencies scanned | **277** across two manifests |
| Packages with live advisories | **8** |
| Issues filed (deduplicated) | **8** |
| Dispatched for remediation | **3** (the `high` severity ones) |
| Pull requests opened | **3** |
| Success rate | **100%** (3/3), all self-rated `high` confidence |
| Median dispatch → verdict | **25.9 minutes** |

The three PRs:

| PR | Fix | Diff |
|---|---|---|
| [#9](https://github.com/james-wall/superset/pull/9) | `jaraco-context` 6.0.1 → 6.1.0 (Zip Slip, CVE-2026-23949) | 1 line |
| [#10](https://github.com/james-wall/superset/pull/10) | `mcp` 1.24.0 → 1.28.1 | 1 line |
| [#11](https://github.com/james-wall/superset/pull/11) | `python-multipart` 0.0.29 → 0.0.31 | 1 line |

Every one is a single-line change to `requirements/development.txt`, on a
correctly-named branch, with a Conventional Commit title — and each was
regenerated with the repo's own `uv` tooling rather than hand-edited, so the
`# via` provenance comments stay intact. That last detail is the tell: a naive
find-and-replace would have corrupted the lockfile's structure. Devin read the
repo's tooling and used it.

Worth noting what *didn't* happen: no PR touched CI config, none bundled
unrelated "cleanups", and none jumped to the newest available version when a
smaller bump cleared the advisory. Those are prompt constraints doing their job.

### A bug this run caught

The first pass reported all three sessions as `blocked — needs a human
decision` while the PRs were already open. Devin had finished the work, filled
in the structured output, and then parked the session in `blocked` awaiting
further instruction. The classifier was reading session liveness before reading
the verdict.

That is the worst bug this system can have — it under-reports delivered value
and sends reviewers chasing work that's already done. The fix (`app/devin.py`,
`classify`) makes the structured verdict authoritative over `status_enum`, with
a regression test pinned to the observed payload. It's a good argument for why
the structured-output contract matters: because the verdict was machine-readable,
the disagreement between "what the session state says" and "what actually
happened" was detectable at all.

---

## Architecture

```
  ┌──────────────────────────────────────────────────────────────────┐
  │  TRIGGERS                                                        │
  │                                                                  │
  │  (1) Scheduled scan          (2) GitHub webhook                  │
  │      OSV.dev vuln check          issues.labeled(`devin-fix`)     │
  │      → files GitHub issues       → real-time dispatch            │
  │                                                                  │
  │  (3) Issue poller — fallback when no inbound webhook can reach   │
  │      the service. Same dispatch path, so it's safe to run both.  │
  └────────────────────────────┬─────────────────────────────────────┘
                               ▼
                   ┌───────────────────────┐
                   │   DISPATCHER          │  dedupe (UNIQUE issue)
                   │   dispatcher.py       │  concurrency cap
                   │                       │  category → prompt
                   │                       │  ACU ceiling per session
                   └───────────┬───────────┘
                               │  POST /v1/sessions
                               ▼
                   ┌───────────────────────┐
                   │   DEVIN SESSION       │  investigate → patch →
                   │                       │  verify → open PR
                   │  structured_output_   │
                   │  schema enforces a    │
                   │  machine-readable     │
                   │  verdict              │
                   └───────────┬───────────┘
                               │  GET /v1/sessions/{id}
                               ▼
                   ┌───────────────────────┐
                   │   RECONCILER          │  poll → classify → persist
                   │   reconciler.py       │  comment outcome on issue
                   │                       │  watchdog on stuck sessions
                   └───────────┬───────────┘
                               ▼
                   ┌───────────────────────┐
                   │   OBSERVABILITY       │  /          dashboard
                   │   metrics.py          │  /metrics   Prometheus
                   │                       │  /api/metrics  JSON
                   └───────────────────────┘
```

### Three decisions worth defending

**1. Devin returns structured output, not prose.**

Every session is created with a `structured_output_schema` requiring an
`outcome` enum, a `confidence` rating, what was actually run to verify, and
notes for the reviewer. This is the difference between an agent you chat with
and an agent you can build a system on top of — the pipeline branches on
`outcome`, so it can tell "opened a PR" apart from "finished having achieved
nothing." Without it, someone has to read transcripts, and the automation has
just moved the bottleneck.

**2. "Blocked" is a first-class success.**

The prompt explicitly instructs Devin to stop and report `blocked` rather than
guess when a task needs a maintainer's judgement. A clean refusal is a triage
signal worth having. A plausible-looking wrong patch is the worst possible
output — it burns reviewer trust, and after enough of them nobody reads the PRs.
Being able to *tune* that tradeoff through the prompt is a large part of why
this works.

**3. Nothing merges itself.**

The pipeline opens PRs and comments on issues. It never merges, never closes an
issue, and never touches CI config. The human review step is retained
deliberately — the goal is to move engineers from *doing* the remediation to
*reviewing* it, which is a ~10x time saving without giving up the control point.

---

## Observability: "how would I know this is working?"

The dashboard at `/` answers that in one screen:

| Metric | Why it's the one that matters |
|---|---|
| **PRs opened** | The actual unit of delivered value. Not sessions started. |
| **Success rate** | Successes ÷ *resolved* attempts. In-flight work is excluded, so the number doesn't drift for reasons unrelated to quality. |
| **Blocked** | Issues needing a human decision. A rising number here means the intake filter needs tuning, not that the agent is broken. |
| **Failed / timed out** | Includes the watchdog's forced timeouts, so a hung session can't hide as "still running". |
| **Median time to verdict** | Dispatch → outcome. Compare against the 30–90 min a human spends. |
| **Confidence mix** | Successes broken down by Devin's self-reported confidence. A drift toward `low` is an early warning that review load is about to rise. |

Also exposed: `/metrics` in Prometheus format (scrape it with whatever the team
already runs), `/api/metrics` as JSON, and an append-only event log so lead-time
numbers are reconstructable rather than trusted.

---

## Running it

### Prerequisites

- Docker + Docker Compose
- A Devin API key (`apk_user_*` or `apk_*`)
- A GitHub PAT with `repo` scope on the target repo
- A fork of `apache/superset` (or any repo you can write to)

### Setup

```bash
cp .env.example .env
```

Fill in `DEVIN_API_KEY`, `GITHUB_TOKEN`, and `GITHUB_REPO`, then:

```bash
docker compose up --build
```

The dashboard is at <http://localhost:8000>.

### Try it without spending anything

`DRY_RUN=true` runs the whole pipeline — triggers, dedupe, state machine,
dashboard — against a fake Devin, with no API calls and no GitHub writes:

```bash
DRY_RUN=true docker compose up --build
```

### The three trigger paths

**Scheduled scan** (what runs in production, every 6h via the `scheduler`
service). Fire it by hand:

```bash
curl -X POST http://localhost:8000/api/scan
```

This reads `requirements/base.txt` and `requirements/development.txt` from the
target repo via the GitHub API, checks every pin against OSV.dev, and files
issues for anything new — deduplicated by a hidden marker in the issue body, so
re-running never double-files. It's throttled to 5 issues per scan, highest
severity first, because the first scan of a repo this size surfaces a lot and
each issue costs money to remediate.

**Webhook** (real-time). Point a repo webhook at
`https://your-host/webhook/github` for `Issues` events, set the same secret in
`GITHUB_WEBHOOK_SECRET`, and labelling an issue `devin-fix` dispatches within
seconds. Signatures are HMAC-verified — an unauthenticated endpoint here is a
way for a stranger to spend your ACU budget.

**Simulated webhook** (for demos and tests, since GitHub can't reach a laptop).
Byte-identical payload and signature; the service can't tell the difference:

```bash
python scripts/simulate_webhook.py --issue 12
```

**Issue poller** (fallback). On by default, every 60s. Picks up anything the
webhook missed. Safe to run alongside the webhook because dispatch deduplicates
on `(repo, issue_number)` at the database level.

### Tests

```bash
python -m pytest tests/ -q
```

22 tests, covering the logic where a bug is expensive: the status classifier
(reporting a failure as a success is the worst thing this system could do),
dispatch gating, deduplication under races, metric arithmetic, and the
requirements-file parser.

---

## Configuration

| Variable | Default | Notes |
|---|---|---|
| `DEVIN_MAX_ACU` | `10` | Hard spend ceiling per session. The single most important guardrail. |
| `MAX_CONCURRENT_SESSIONS` | `3` | Blast-radius cap. Excess issues are deferred, not dropped. |
| `SESSION_TIMEOUT_MINUTES` | `90` | Watchdog. Past this, a session is marked `timed_out` instead of polled forever. |
| `TRIGGER_LABEL` | `devin-fix` | The human control point. Nothing dispatches without it. |
| `POLL_ISSUES` | `true` | Fallback trigger. |
| `DRY_RUN` | `false` | Full pipeline, no external calls. |

---

## What I'd build next

- **Close the loop on review outcomes.** Right now success = PR opened. The
  metric that actually matters is PR *merged*, and whether a human had to push
  follow-up commits. A `pull_request` webhook feeding merge/close/review-comment
  events back into the same store turns this from an activity dashboard into a
  quality one — and gives you the data to tune the prompt against real reviewer
  behaviour.
- **Route on predicted difficulty.** A cheap triage session (already scaffolded
  in `prompts.build_triage_prompt`) classifies and scores an issue before the
  expensive remediation session runs, so low-suitability work never gets
  dispatched. Pays for itself immediately on a repo with a large backlog.
- **Feed reviewer corrections back as Devin Knowledge.** Every "you missed the
  lockfile in `superset-frontend/`" comment is training data. Writing those into
  org-level knowledge notes via the API means the same mistake isn't repeated
  next sprint — this is the compounding advantage over a static scanner.
- **Widen intake.** The dispatcher takes a normalised issue shape, so Jira,
  Snyk, Semgrep, or a flaky-test detector are each a small adapter, not a
  rewrite.
- **Staged autonomy.** Start with `devin-fix` applied by hand (where this is
  now). Once the success rate holds on a category, auto-label that category from
  the scanner. Patch-version security bumps with green CI are the obvious first
  candidate for full autonomy.

---

## Layout

```
app/
  config.py       env-driven settings + validation
  db.py           SQLite state + append-only event log
  devin.py        Devin API client, output schema, status classifier
  github.py       minimal GitHub REST client
  prompts.py      prompt construction (scope, done-criteria, guardrails)
  dispatcher.py   issue → session, with dedupe and capacity limits
  reconciler.py   background poll loop, watchdog, outcome reporting
  scanner.py      OSV.dev dependency scan → GitHub issues
  metrics.py      aggregations for dashboard + Prometheus
  dashboard.py    server-rendered HTML, no build step
  main.py         FastAPI app: webhook, dashboard, metrics
scripts/
  simulate_webhook.py   replay a signed GitHub webhook locally
tests/
  test_pipeline.py
```

A note on where the effort went: the prompt in `prompts.py` and the classifier
in `devin.py` are the two files that most determine whether this produces
mergeable PRs or noise. The scanner and the dashboard are conventional; those
two are the ones I'd hand to a reviewer first.
