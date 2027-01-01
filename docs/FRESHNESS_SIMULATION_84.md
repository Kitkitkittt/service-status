# Issue `#84` — 288-Slot / 24-Hour Freshness & Watchdog Failover Simulation Report

This document records the methodology, mathematical SLA bounds, and offline verification evidence for the 24-hour (288 five-minute slot) GitHub Actions cron-dropout and watchdog failover simulation suite in [tests/test_freshness_24h_simulation.py](../tests/test_freshness_24h_simulation.py).

It builds directly on the `#84` workflow hardening, zero-secret freshness watchdog, and outage-vs-missed-observation taxonomy documented in [docs/freshness-architecture.md](freshness-architecture.md).

---

## 1. Empirical November 18, 2026 (`#84`) Failure Baseline

Git history on the published `status-data` branch documents the exact scheduler-dropout failure mode that motivated `#84`. Despite `.github/workflows/uptime.yml` declaring `cron: "2-59/5 * * * *"` (288 expected runs per 24-hour UTC day), GitHub Actions dropped nearly all scheduled invocations on November 18, 2026:

| `status-data` Commit | Published At (UTC) | `Uptime CI` Run ID | `monitor.startedAt` (UTC) | Gap Since Prior `Uptime CI` Run | Observed Check State |
| --- | --- | ---: | --- | --- | --- |
| `4e7dcac1` (plus 3 duplicate publishes `538c1900`, `2b7404c7`, `cce667cc`) | `2026-11-18T02:42:09Z` – `05:02:36Z` | `44219678087` | `2026-11-18T01:57:25Z` | Anchor (tunnel HTTP 530 incident) | 14 down (tunnel + Wiki), 7 up |
| `69bda6e4` | `2026-11-18T07:50:25Z` | `44261726165` | `2026-11-18T07:48:13Z` | **5h 50m 48s** (350.8 min) | Tunnel services recovered; 4 Wiki checks down |
| `16cabc82` | `2026-11-18T09:53:03Z` | `44279809841` | `2026-11-18T09:51:17Z` | **2h 03m 04s** (123.1 min) | Unchanged |
| `b86ade00` | `2026-11-18T18:28:22Z` | `44369783890` | `2026-11-18T18:26:45Z` | **8h 35m 28s** (515.5 min) | Unchanged |
| `c7ca639f` | `2026-11-19T00:40:49Z` | `44430733736` | `2026-11-19T00:39:18Z` | **6h 12m 33s** (372.6 min) | Unchanged |

Two compounding failure modes appear directly in this trace:

1. **98.96% scheduled-slot dropout (3 surviving scheduled runs across 288 slots):** After the initial `status-data` launch, only 3 scheduled `Uptime CI` runs executed for the remainder of November 18 (`07:48:13Z`, `09:51:17Z`, `18:26:45Z`), leaving multi-hour blind spots up to **515.5 minutes (8.6 hours)** and keeping published monitoring stale for **94.9% of the day (1,367 / 1,440 minutes)**.
2. **Outage-into-blackout ambiguity:** During the 5h 50m gap after `01:57:25Z`, tunnel-hosted services recovered unobserved while the status snapshot remained frozen on stale `down` statuses. Any monitor that conflates stale observations with fresh service failures produces false active outage alarms; any monitor that hides staleness produces false green availability.

---

## 2. Simulation Architecture & Real-Code Coverage

The test suite in [tests/test_freshness_24h_simulation.py](../tests/test_freshness_24h_simulation.py) executes a deterministic, 1-minute-resolution discrete-event simulation across **1,440 simulated minutes (288 five-minute slots)** with zero network access, zero secrets, and zero wall-clock sleeps. Rather than mocking away business logic, it drives the repository's actual production modules and configuration files:

- **[scripts/freshness_watchdog.py](../scripts/freshness_watchdog.py):** Invoked via `GitHubActionsClient` (over an in-memory HTTP opener enforcing at-most-once `POST`), `analyze_workflow_runs`, `evaluate_snapshot_lag`, `classify_snapshot_incidents`, and the full `main()` CLI entrypoint.
- **[.github/workflows/](../.github/workflows/):** Concurrency group names, `cancel-in-progress` policies, `timeout-minutes` bounds, and cron expressions are parsed directly from `uptime.yml`, `response-time.yml`, `summary.yml`, `graphs.yml`, `site.yml`, `status-data.yml`, and `freshness-watchdog.yml`.
- **[scripts/uptime-dispatch/uptime_dispatch.py](../scripts/uptime-dispatch/uptime_dispatch.py):** Tested directly under multi-threaded contention using real OS `fcntl.flock` locks, atomic `os.replace` + `fsync` state persistence, 270-second jitter guards, and `held -> rearm` circuit-breaker recovery across all 288 slots.
- **[scripts/status_data.py](../scripts/status_data.py):** Executed against an isolated temporary Git repository populated from tracked `.upptimerc.yml`, `catalog.yml`, `contracts/tele-proxy.json`, `history/`, and `graphs/` fixtures to verify byte-for-byte snapshot idempotency and non-corrupting history/graph transitions.
- **[assets/uptime-bars.js](../assets/uptime-bars.js) & [examples/heartbeat/cloudflare-worker/worker.js](../examples/heartbeat/cloudflare-worker/worker.js):** Cross-checked in Node.js against Python watchdog outputs to prove 100% taxonomy and dispatch-decision parity across both runtimes.

---

## 3. Mathematical SLA Bounds & Quantitative 288-Slot Results

For a watchdog polling on cadence $T_w$ with proactive heal threshold $H$ and freshness SLA $S = 20\text{ min}$, the first tick after a run at $t_0$ that satisfies $t_k - t_0 \ge H$ is strictly bounded by:

$$H \le t_k - t_0 < H + T_w$$

- With an external 5-minute watchdog ($T_w = 5\text{ min}$, $H = 15\text{ min}$ — matching `examples/heartbeat/cloudflare-worker/wrangler.toml`, `examples/heartbeat/systemd/`, and `examples/heartbeat/cron/`): **every backup dispatch triggers in $[15, 20)\text{ min}$, strictly inside the $\le 20$-minute SLA window** across all 5 minute-modulo phases (`0..4`) and even under 0/288 total GitHub cron blackout.
- Because GitHub runner queue startup ($\Delta_{\text{queue}}$) and probe/publish duration ($\Delta_{\text{exec}} + \Delta_{\text{pub}}$) add ~1–2 minutes after a dispatch HTTP 204, two operational configurations eliminate even brief in-flight snapshot staleness (achieving **0 / 1,440 stale snapshot minutes**):
  1. **Dual offset external watchdogs** (`systemd` on `1-59/5` + Cloudflare Worker on `4-59/5`, effective $T_w \le 3\text{ min}$): triggers in $[15, 18)\text{ min}$ with default $H = 15\text{ min}$.
  2. **Single 5-minute watchdog with 1-minute queue headroom** ($H = 14\text{ min}$, $T_w = 5\text{ min}$): triggers in $[14, 19)\text{ min}$, absorbing up to 60 seconds of runner startup delay while keeping every inter-run `run_started_at` gap $\le 20.0\text{ min}$.
- By contrast, the **zero-secret in-repo CI watchdog** (`.github/workflows/freshness-watchdog.yml`, 15-minute cadence `9,24,39,54 * * * *`) alone has $H + T_w = 30\text{ min}$. It compresses the 515.5-minute Nov 18 gap down to $\le 30\text{ min}$ as a zero-secret safety net, while an external 5-minute heartbeat enforces the strict $\le 20$-minute SLA independent of GitHub's own scheduler.

### Measured 288-Slot (24-Hour) Simulation Matrix

All numbers below are directly measured by the deterministic simulator (default simulated queue delay 20s, probe duration 40s, snapshot handoff 15s, snapshot publish 25s, except where noted):

| Simulation Scenario (288 Slots / 1,440 Min) | Surviving GitHub Crons | Watchdog Dispatches | Dispatch Trigger Age (Min–Max) | Dispatches > 20m SLA | Max Inter-Run Start Gap | Inter-Run Gaps > 20m | Published Snapshot Stale Min | Max Concurrent Upptime Writers |
| --- | ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: |
| **Nov 18 Baseline (No Watchdog)** | 3 / 288 | 0 | — | 0 | **515.47 min (8.6 h)** | 3 | **1,367 (94.9%)** | 1 |
| **Nov 18 + In-Repo CI Watchdog (`9,24,39,54`, 15m)** | 3 / 288 | 47 | 17.72–29.67 min | 46 | 30.00 min | 47 | 497 (34.5%) | 1 |
| **Nov 18 + Cloudflare Worker (`4-59/5`, `heal=15m`)** | 3 / 288 | 70 | 15.78–19.67 min | **0** | **20.00 min** | **0** | 66 (4.6%) | 1 |
| **Nov 18 + systemd/cron (`1-59/5`, `heal=15m`)** | 3 / 288 | 70 | 17.78–19.72 min | **0** | 20.05 min\* | 1\* | 68 (4.7%) | 1 |
| **Nov 18 + Dual CI + systemd (`15m` + `5m`, `heal=15m`)** | 3 / 288 | 75 | 16.67–19.67 min | **0** | **20.00 min** | **0** | 36 (2.5%) | 1 |
| **Nov 18 + Dual External (`1-59/5` + `4-59/5`, `heal=15m`)** | 3 / 288 | 81 | 15.78–17.72 min | **0** | **18.05 min** | **0** | **0 (0.0%)** | 1 |
| **Nov 18 + Single 5m (`1-59/5`, `heal=14m`, 60s queue)** | 2 / 288\*\* | 95 | 14.00–17.78 min | **0** | **18.78 min** | **0** | **0 (0.0%)** | 1 |
| **Total Cron Blackout (`0 / 288`) + Cloudflare 5m** | 0 / 288 | 72 | 17.00–19.67 min | **0** | **20.00 min** | **0** | 71 (4.9%) | 1 |
| **Healthy `288 / 288` Cron + All 3 Watchdogs Active** | 288 / 288 | **0** | — | **0** | **5.00 min** | **0** | **0 (0.0%)** | 1 |

\* *Exact sub-minute boundary case captured by the simulator:* Surviving cron `2026-11-18T09:51:17Z` started 17 seconds after `:51:00`, so the `10:06:00Z` systemd tick saw `14m 43s` (< 15m) and skipped, the `10:11:00Z` tick dispatched at `19m 43s` (**strictly `<= 20.0 min`**), and the 20s runner queue delay placed `run_started_at` at `10:11:20Z` (`20.05 min`). Setting `--heal-after-minutes 14` or running dual offset watchdogs (`1-59/5` + `4-59/5`) eliminates this 3-second boundary entirely even under 60s queue latency.

\*\* When a queued watchdog run at `:51:00` overlapped an incoming cron at `09:51:17Z`, GitHub Actions `cancel-in-progress: false` deduplicated the queued slot cleanly with zero overlap and zero SLA breach.

---

## 4. Verified Invariants

### A. Strict `#60–#63` Service-Outage vs Missed-Observation Separation

Verified across every single minute of the 1,440-minute Nov 18 baseline replay, the Nov 18 `01:57 -> 07:48` tunnel outage-into-blackout sequence, composite partial outage/degraded/staggered-recovery bursts, and mixed per-check snapshots:

- **Zero false `#60–#63` outage alerts during cron dropouts:** Across all 1,367 stale minutes of the Nov 18 baseline replay, `confirmed_service_outages == []` and `incident_class == "missed_observation"`.
- **Zero false green freshness during cron dropouts:** Whenever observation age exceeds 20 minutes, `monitoring_stale == True`, `healthy_checks == []`, and every stale `up` check moves to `missed_observations`.
- **Outage-into-blackout honesty:** During the Nov 18 `01:57:25Z` tunnel incident, tunnel checks classify as `service_outage` while evidence age is `<= 20 min`, then transition cleanly at `20m 01s` to `stale_outage` (`confirmed_service_outages == []`, `incident_class == "missed_observation"`) so unverified stale failures are never conflated with freshly confirmed outages.
- **Partial outage & staggered recovery fidelity:** Simultaneous `9router` + `tele-proxy` outages (`service_outage`), overlapping `grafana` degradation (`service_degraded`), targeted `langfuse-readiness` failure, and staggered recoveries report exact affected slugs without contaminating healthy external checks.
- **Cross-runtime Python ↔ JavaScript parity:** `scripts/freshness_watchdog.py` (`classify_snapshot_incidents`, `analyze_workflow_runs`) matches `assets/uptime-bars.js` (`freshnessSummary`, `classifyObservation`) and `examples/heartbeat/cloudflare-worker/worker.js` (`evaluateWorkerAction`) 100% across all classification states and edge boundaries.

### B. Concurrency Locks, Anti-Lockup Timeouts, & Idempotent State Writes

Verified across all four persistence and scheduling layers:

1. **GitHub Actions concurrency isolation (`.github/workflows/*.yml`):** Simultaneous storms of `Uptime CI`, `Response Time CI`, `Summary CI`, `Graphs CI`, and manual dispatches serialize strictly to `max_concurrent_upptime_writers == 1` with zero overlapping `[started_at, completed_at)` history/graph write intervals. `Static Site CI` (`...-site`) runs concurrently with `Uptime CI` without delaying a single 5-minute check. A hung `Uptime CI` run terminates at its configured `timeout-minutes: 10` rather than locking the writer group for 360 minutes.
2. **Multi-watchdog deduplication & seamless handback:** Running the in-repo CI watchdog, Cloudflare Worker, and systemd timer concurrently produces zero duplicate dispatches inside the 5-minute cooldown window, yields immediately to `0` dispatches during healthy GitHub cron recovery windows, and heals dropped `workflow_run` snapshot handoffs via `--heal-snapshot`.
3. **OS `fcntl.flock` concurrency lock & durable state (`scripts/uptime-dispatch/uptime_dispatch.py`):** 8 concurrent threads racing on the exact same 5-minute UTC slot produce strictly 1 accepted POST and 7 clean lock/slot rejections. Driving all 288 slots — including an injected HTTP 503 circuit hold at slot 100, fail-closed rejection while held, and custodian `rearm` at slot 101 — preserves `0600` atomic JSON state and schema-4 invariants with zero duplicate dispatches.
4. **Idempotent snapshot builds & non-corrupting history/graphs (`scripts/status_data.py`):** Executing 4 concurrent `status_data.py snapshot` builds per commit across real Git `down -> up -> up` transitions yields byte-for-byte identical `status.json` (v1) and `status-v2.json` (v2) outputs, monotonic `lastEvidenceAt` values, valid `history/*.yml` files, and unchanged SHA-256 hashes on `graphs/` assets.

---

## 5. Offline Reproduction Commands

All checks run strictly offline with zero credentials or GitHub API mutations:

```bash
python3 -m pytest -v tests/test_freshness_24h_simulation.py
python3 -m pytest -q tests/
python3 scripts/status_data.py check
python3 scripts/uptime-dispatch/test_uptime_dispatch.py
node --test tests/uptime-bars.test.js tests/heartbeat-worker.test.mjs
git diff --check
```
