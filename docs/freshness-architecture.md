# Uptime Freshness Architecture (`#84`)

## Diagnosis: why 5-minute GitHub Actions crons miss multi-hour windows

GitHub Actions `schedule` triggers are best-effort and are frequently delayed or dropped on public repositories. Empirical history on the `status-data` branch showed repeated 5–10 hour gaps despite `uptime.yml` declaring `cron: "2-59/5 * * * *"`.

Four compounding causes were identified in the repository:

1. **GitHub Actions cron throttling & silent drops:** Scheduled triggers are queued behind platform load (especially at `:00` UTC) and silently dropped when backlogged, or disabled automatically after 60 days without commits.
2. **Global concurrency contention:** `Static Site CI` (`site.yml`) shared the same `${repo}-${ref}-upptime` concurrency group as `Uptime CI`, even though `site.yml` only reads `master` and deploys to `gh-pages`. Meanwhile `Graphs CI` and `Summary CI` both fired at `0 0 * * *`, colliding head-on at midnight UTC while `cancel-in-progress: false` dropped excess queued runs.
3. **Unbounded job timeouts:** None of the workflow jobs declared `timeout-minutes`, inheriting GitHub Actions' 360-minute (6-hour) default. A single hung network call or site build could hold the concurrency group for hours.
4. **No automated freshness watchdog or outage-vs-gap separation in CI:** While the status page warned after 20 minutes, no server-side watchdog checked run freshness, separated scheduler delays from real service outages (`#60`–`#63`), or triggered bounded recovery runs.

## Defense-in-depth freshness design

### 1. Workflow concurrency, timeout, schedule, and retry hygiene

- **Bounded `timeout-minutes` on every job and critical step:**
  - `uptime.yml`: job `10` min (`Check endpoint status`: `7` min, checkout: `2` min)
  - `response-time.yml` & `summary.yml`: job `15` min (action step: `12` min)
  - `graphs.yml`: job `20` min (action step: `15` min)
  - `site.yml`: job `20` min
  - `status-data.yml`: `validate` `10` min, `publish` `10` min
  - `freshness-watchdog.yml`: job `5` min
- **Decoupled concurrency groups:**
  - The four `master`-writing Upptime workflows (`uptime.yml`, `response-time.yml`, `summary.yml`, `graphs.yml`) stay serialized under `...-upptime` (`cancel-in-progress: false`) to avoid Git push races, while retaining their full `verify_upptime_revision.sh` and `verify_action_package.py` integrity gates.
  - `site.yml` uses its own `...-site` concurrency group so Pages builds never block `Uptime CI`.
  - `status-data.yml` uses `status-data-master` (publish) and `status-data-validate-<ref>` (PR validation).
  - `freshness-watchdog.yml` uses `...-freshness-watchdog` (`cancel-in-progress: true`).
- **Off-peak staggered daily crons:**
  - `response-time.yml`: `23 23 * * *`
  - `summary.yml`: `17 0 * * *`
  - `graphs.yml`: `37 0 * * *`
  - `site.yml`: `43 1 * * *`
  - `freshness-watchdog.yml`: `9,24,39,54 * * * *`
- **Bounded retries in `status-data.yml`:** Transient GitHub API and `status-data` branch push errors retry up to 3 times with backoff so snapshots are not silently dropped.

### 2. Zero-secret CI Freshness Watchdog (`freshness-watchdog.yml` + `scripts/freshness_watchdog.py`)

- Runs on an independent off-peak 15-minute schedule (`9,24,39,54 * * * *`) using only `github.token` (`contents: read`, `actions: write` — **zero custom secrets**).
- Evaluates the latest completed `success` run of `uptime.yml` on `master` against the **20-minute freshness SLA** (`--sla-minutes 20`) and a proactive **15-minute self-heal threshold** (`--heal-after-minutes 15`).
- Refuses to dispatch if:
  - Freshness is still inside the heal threshold,
  - An `Uptime CI` run is already `queued` / `in_progress` / `waiting`,
  - A `workflow_dispatch` or `repository_dispatch` run was created within the 5-minute cooldown window, or
  - Timestamps exhibit invalid future clock skew (`> 60s`).
- Never retries `POST` dispatches (at-most-once per invocation) and refuses HTTP redirects.
- Checks `status-data.yml` publication lag against the latest successful `Uptime CI` run so missed `workflow_run` handoffs also self-heal.

### 3. Explicit missed-observation vs service-outage separation

Both `scripts/freshness_watchdog.py` and `assets/uptime-bars.js` maintain strict taxonomy separation so GitHub Actions scheduler gaps never masquerade as product outages (`#60`–`#63`):

| Classification | Condition | Meaning |
| --- | --- | --- |
| `operational` | `status == "up"` and age `<= 20 min` | Confirmed healthy within SLA |
| `service_outage` | `status == "down"` and age `<= 20 min` | Confirmed active service outage (real incident) |
| `service_degraded` | `status == "degraded"` and age `<= 20 min` | Confirmed active degradation |
| `missed_observation` | `status == "up"` (or `"unknown"`) and age `> 20 min` | Scheduler/monitoring gap — **NOT a service outage** |
| `stale_outage` / `stale_degraded` | `status` down/degraded and age `> 20 min` | Last-known outage; monitoring is stale so current recovery state is unverified |
| `monitoring_pending` | Missing or future-skewed timestamp | Awaiting valid observation |

The watchdog also classifies scheduler failures separately:
- `healthy` — within freshness window
- `run_in_progress` — `Uptime CI` run currently queued or running
- `workflow_execution_failure` — a run started more recently than the last success and failed/timed out
- `cron_schedule_gap` — no run started within the window (GitHub cron throttling/drop)

### 4. Optional external heartbeat triggers (zero-secret templates)

Because GitHub Actions can degrade all scheduled triggers simultaneously, an external scheduler provides independent freshness assurance. Ready-to-adapt templates live under `examples/heartbeat/` (all using placeholder env vars or credential stores — never commit tokens or private hostnames):

1. **systemd service + timer (`examples/heartbeat/systemd/`):**
   - Uses `LoadCredential=github-token:/etc/credstore/service-status-github-token` with a fine-grained PAT scoped strictly to `Kitkitkittt/service-status` (`Actions: Read and write` only) and invokes `scripts/freshness_watchdog.py --dispatch-mode workflow_dispatch --heal --heal-snapshot`.
   - Complements the existing custodial `repository_dispatch` circuit-breaker script in `scripts/uptime-dispatch/uptime_dispatch.py`.
2. **POSIX cron (`examples/heartbeat/cron/service-status-freshness.cron`):**
   - Uses `flock -n` for single-flight locking and sources `GITHUB_TOKEN` from a `0600` env file outside version control.
3. **Cloudflare Worker Cron Trigger (`examples/heartbeat/cloudflare-worker/`):**
   - Serverless, independent of both GitHub's cron scheduler and self-hosted Linux uptime.
   - Provision the secret with `wrangler secret put GITHUB_TOKEN` (fine-grained PAT with `Actions: Read and write` only) and deploy `worker.js` + `wrangler.toml`.
   - Only dispatches `uptime.yml` when freshness exceeds `FRESHNESS_HEAL_AFTER_MINUTES`, no run is active, and cooldown has elapsed — sending zero dispatches while GitHub's own schedule is healthy.

## Offline verification

Run all freshness, watchdog, dispatcher, worker, and workflow-YAML validation tests without network access or credentials:

```bash
python3 scripts/status_data.py check
python3 -m unittest discover -s tests -p '*_test.py' -v
python3 scripts/uptime-dispatch/test_uptime_dispatch.py
node --test tests/uptime-bars.test.js tests/heartbeat-worker.test.mjs
```
