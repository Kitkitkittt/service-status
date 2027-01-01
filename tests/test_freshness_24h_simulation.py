"""End-to-end 288-slot / 24h freshness simulation & watchdog failover suite (#84).

Replays the November 18, 2026 GitHub Actions cron-dropout incident (3 surviving
scheduled runs across 288 five-minute cron slots), total cron blackouts, and
partial #60-#63 product outage & recovery bursts against the real repository
components:
  - scripts/freshness_watchdog.py (CLI, run analysis, snapshot lag, taxonomy)
  - scripts/uptime-dispatch/uptime_dispatch.py (flock StateStore & circuit breaker)
  - scripts/status_data.py (real git-backed v1/v2 snapshot generation)
  - .github/workflows/*.yml (live concurrency groups, timeouts, schedules)
  - assets/uptime-bars.js & examples/heartbeat/cloudflare-worker/worker.js (JS parity)

Strictly offline, deterministic, zero-network, zero-secret, fast (<10s).
"""

from __future__ import annotations

import concurrent.futures
import contextlib
from dataclasses import dataclass, field
import datetime as dt
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_DIR = ROOT / ".github/workflows"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


watchdog = _load_module("freshness_watchdog_sim", ROOT / "scripts/freshness_watchdog.py")
uptime_dispatch = _load_module(
    "uptime_dispatch_sim", ROOT / "scripts/uptime-dispatch/uptime_dispatch.py"
)

# ---------------------------------------------------------------------------
# Repository metadata loaded directly from tracked YAML/JSON contracts
# ---------------------------------------------------------------------------

def load_workflow_doc(name: str) -> dict:
    return yaml.load(
        (WORKFLOWS_DIR / name).read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )


def load_active_checks() -> list[dict]:
    """Load the active check inventory from .upptimerc.yml, catalog.yml, and contracts/."""
    sites = yaml.safe_load((ROOT / ".upptimerc.yml").read_text(encoding="utf-8"))["sites"]
    catalog_doc = yaml.safe_load((ROOT / "catalog.yml").read_text(encoding="utf-8"))
    tele = json.loads((ROOT / "contracts/tele-proxy.json").read_text(encoding="utf-8"))
    group_by_slug = {slug: entry[0] for slug, entry in catalog_doc["checks"].items()}
    for check in tele["checks"]:
        group_by_slug[check["slug"]] = "tele-proxy"
    return [
        {
            "slug": site["slug"],
            "name": site["name"],
            "group": group_by_slug[site["slug"]],
            "url": site["url"],
            "expectedStatusCodes": site["expectedStatusCodes"],
        }
        for site in sites
    ]


ACTIVE_CHECKS = load_active_checks()
ACTIVE_SLUGS = [c["slug"] for c in ACTIVE_CHECKS]
TUNNEL_GROUPS = frozenset({"9router", "tele-proxy", "grafana", "langfuse"})
TUNNEL_SLUGS = [c["slug"] for c in ACTIVE_CHECKS if c["group"] in TUNNEL_GROUPS]
EXTERNAL_SLUGS = [c["slug"] for c in ACTIVE_CHECKS if c["group"] not in TUNNEL_GROUPS]

# Empirical November 18, 2026 surviving scheduled Uptime CI start timestamps
# observed on origin/status-data (3 scheduled runs across 288 five-minute slots):
#   - 2026-11-18T07:48:13Z (runId 44261726165)
#   - 2026-11-18T09:51:17Z (runId 44279809841)
#   - 2026-11-18T18:26:45Z (runId 44369783890)
NOV18_DAY_START = dt.datetime(2026, 11, 18, 0, 0, 0, tzinfo=dt.timezone.utc)
NOV18_PRE_WINDOW_ANCHOR = dt.datetime(2026, 11, 17, 23, 57, 0, tzinfo=dt.timezone.utc)
NOV18_TUNNEL_INCIDENT_ANCHOR = dt.datetime(2026, 11, 18, 1, 57, 25, tzinfo=dt.timezone.utc)
NOV18_SURVIVING_CRON_RUNS = (
    dt.datetime(2026, 11, 18, 7, 48, 13, tzinfo=dt.timezone.utc),
    dt.datetime(2026, 11, 18, 9, 51, 17, tzinfo=dt.timezone.utc),
    dt.datetime(2026, 11, 18, 18, 26, 45, tzinfo=dt.timezone.utc),
)


def parse_cron_minutes(expr: str) -> set[int]:
    """Expand the minute field of a 5-field cron expression into {0..59}."""
    minute_field = expr.split()[0]
    minutes: set[int] = set()
    for part in minute_field.split(","):
        if "/" in part:
            range_part, step_str = part.split("/", 1)
            step = int(step_str)
            if range_part == "*":
                start, end = 0, 59
            else:
                start, end = map(int, range_part.split("-", 1))
            minutes.update(range(start, end + 1, step))
        elif "-" in part:
            start, end = map(int, part.split("-", 1))
            minutes.update(range(start, end + 1))
        elif part == "*":
            minutes.update(range(60))
        else:
            minutes.add(int(part))
    return minutes


# ---------------------------------------------------------------------------
# Stateful discrete-event GitHub Actions & Freshness Watchdog simulator
# ---------------------------------------------------------------------------

@dataclass
class SimRun:
    id: int
    workflow: str
    event: str
    concurrency_group: str
    cancel_in_progress: bool
    timeout_minutes: int
    created_at: dt.datetime
    queue_delay: dt.timedelta
    duration: dt.timedelta
    will_fail_conclusion: str | None = None
    head_branch: str = "master"
    head_sha: str = "a" * 40
    status: str = "queued"  # queued | in_progress | completed
    conclusion: str | None = None
    run_started_at: dt.datetime | None = None
    completed_at: dt.datetime | None = None

    def to_api_dict(self) -> dict:
        return {
            "id": self.id,
            "event": self.event,
            "status": self.status,
            "conclusion": self.conclusion,
            "head_branch": self.head_branch,
            "head_sha": self.head_sha,
            "created_at": watchdog.format_utc(self.created_at),
            "run_started_at": watchdog.format_utc(self.run_started_at) if self.run_started_at else None,
            "updated_at": watchdog.format_utc(self.completed_at or self.run_started_at or self.created_at),
        }


@dataclass
class WatchdogSpec:
    """Configuration for a watchdog instance running inside the 24h simulation."""

    name: str
    cron_minutes: set[int]
    sla_minutes: int = 20
    heal_after_minutes: int = 15
    cooldown_minutes: int = 5
    heal_snapshot: bool = True
    dispatch_mode: str = "workflow_dispatch"
    active_window: tuple[dt.datetime, dt.datetime] | None = None
    disabled_ranges: list[tuple[dt.datetime, dt.datetime]] = field(default_factory=list)

    def is_enabled(self, now: dt.datetime) -> bool:
        if self.active_window is not None:
            start, end = self.active_window
            if not (start <= now < end):
                return False
        return not any(start <= now < end for start, end in self.disabled_ranges)


class _FakeHTTPResponse:
    def __init__(self, status: int, body: bytes):
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body

    def close(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _SimAPIOpener:
    """In-memory urllib opener wired directly to GitHubActionsSimulator."""

    def __init__(self, sim: "GitHubActionsSimulator"):
        self.sim = sim

    def open(self, request, timeout=None):
        method = request.get_method()
        parsed = urllib.parse.urlsplit(request.full_url)
        query = urllib.parse.parse_qs(parsed.query)
        body = json.loads(request.data.decode("utf-8")) if request.data else None

        if method == "GET":
            m = re.fullmatch(
                r"/repos/[^/]+/[^/]+/actions/workflows/([^/]+)/runs",
                parsed.path,
            )
            if not m:
                raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, None)
            workflow = m.group(1)
            branch = (query.get("branch") or ["master"])[0]
            per_page = int((query.get("per_page") or ["20"])[0])
            payload = {"workflow_runs": self.sim.api_list_runs(workflow, branch, per_page=per_page)}
            return _FakeHTTPResponse(200, json.dumps(payload).encode("utf-8"))

        if method == "POST":
            m_wf = re.fullmatch(
                r"/repos/[^/]+/[^/]+/actions/workflows/([^/]+)/dispatches",
                parsed.path,
            )
            if m_wf:
                status = self.sim.api_dispatch_workflow(m_wf.group(1), body["ref"])
                if status == 204:
                    return _FakeHTTPResponse(204, b"")
                raise urllib.error.HTTPError(request.full_url, status, "Injected Error", {}, None)
            if re.fullmatch(r"/repos/[^/]+/[^/]+/dispatches", parsed.path):
                status = self.sim.api_dispatch_repository(body["event_type"])
                if status == 204:
                    return _FakeHTTPResponse(204, b"")
                raise urllib.error.HTTPError(request.full_url, status, "Injected Error", {}, None)
            raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, None)

        raise AssertionError(f"Unsupported HTTP method {method}")


class GitHubActionsSimulator:
    """Discrete-event simulator of GitHub Actions + Upptime + Status Data + Watchdogs.

    Reads real concurrency groups and timeout-minutes straight from
    .github/workflows/*.yml so simulation invariants cannot drift from live CI.
    """

    def __init__(
        self,
        start: dt.datetime,
        *,
        initial_uptime_run_at: dt.datetime | None = None,
        initial_check_statuses: dict[str, str] | None = None,
        service_health_fn=None,
        uptime_queue_delay: dt.timedelta = dt.timedelta(seconds=20),
        uptime_duration: dt.timedelta = dt.timedelta(seconds=40),
        snapshot_delay: dt.timedelta = dt.timedelta(seconds=15),
        snapshot_duration: dt.timedelta = dt.timedelta(seconds=25),
        dropped_snapshot_handoff_runs: set[int] | None = None,
        injected_post_failures: dict[dt.datetime, int] | None = None,
        injected_uptime_failures: set[dt.datetime] | None = None,
        injected_uptime_hangs: set[dt.datetime] | None = None,
    ):
        self.start = start
        self.now = start
        self.next_run_id = 1000
        self.runs: list[SimRun] = []
        self._open_runs: list[SimRun] = []
        self._runs_by_workflow: dict[str, list[SimRun]] = {}
        self._group_last_completed_at: dict[str, dt.datetime] = {}
        self._latest_uptime_success: SimRun | None = None
        self.service_health_fn = service_health_fn or (lambda _t: {})
        self.uptime_queue_delay = uptime_queue_delay
        self.uptime_duration = uptime_duration
        self.snapshot_delay = snapshot_delay
        self.snapshot_duration = snapshot_duration
        self.dropped_snapshot_handoff_runs = set(dropped_snapshot_handoff_runs or ())
        self.injected_post_failures = dict(injected_post_failures or {})
        self.injected_uptime_failures = set(injected_uptime_failures or ())
        self.injected_uptime_hangs = set(injected_uptime_hangs or ())

        # Load real concurrency & timeout definitions from tracked workflow files.
        self.workflow_meta: dict[str, dict] = {}
        for wf_name in (
            "uptime.yml",
            "response-time.yml",
            "summary.yml",
            "graphs.yml",
            "site.yml",
            "status-data.yml",
            "freshness-watchdog.yml",
        ):
            doc = load_workflow_doc(wf_name)
            if wf_name == "status-data.yml":
                job = doc["jobs"]["publish"]
                conc = job["concurrency"]
            else:
                job = next(iter(doc["jobs"].values()))
                conc = job.get("concurrency") or doc["concurrency"]
            self.workflow_meta[wf_name] = {
                "group": conc["group"],
                "cancel_in_progress": str(conc.get("cancel-in-progress", "false")).lower() == "true",
                "timeout_minutes": int(job["timeout-minutes"]),
            }

        # State tracking & metrics
        self.current_check_state: dict[str, dict] = {}
        self.published_snapshot: dict | None = None
        self.dispatch_events: list[dict] = []
        self.snapshot_dispatch_events: list[dict] = []
        self.skipped_events: list[dict] = []
        self.classification_trace: list[dict] = []
        self.max_concurrent_upptime_writers = 0
        self.max_concurrent_snapshot_writers = 0
        self.concurrent_site_and_uptime_overlap_seen = False
        self.history_write_log: list[dict] = []
        self.graph_write_log: list[dict] = []
        self.corrupted_writes = 0
        self.post_attempts = 0
        self._active_upptime_writer_lock = False

        # Initialize check statuses and optional pre-window baseline run + snapshot.
        initial_statuses = initial_check_statuses or {}
        for chk in ACTIVE_CHECKS:
            slug = chk["slug"]
            self.current_check_state[slug] = {
                "slug": slug,
                "name": chk["name"],
                "group": chk["group"],
                "status": initial_statuses.get(slug, "up"),
                "lastEvidenceAt": watchdog.format_utc(initial_uptime_run_at) if initial_uptime_run_at else None,
            }

        if initial_uptime_run_at is not None:
            seed_uptime = SimRun(
                id=self._alloc_id(),
                workflow="uptime.yml",
                event="schedule",
                concurrency_group=self.workflow_meta["uptime.yml"]["group"],
                cancel_in_progress=False,
                timeout_minutes=self.workflow_meta["uptime.yml"]["timeout_minutes"],
                created_at=initial_uptime_run_at,
                queue_delay=dt.timedelta(0),
                duration=self.uptime_duration,
                status="completed",
                conclusion="success",
                run_started_at=initial_uptime_run_at,
                completed_at=initial_uptime_run_at + self.uptime_duration,
            )
            self.runs.append(seed_uptime)
            self._runs_by_workflow.setdefault("uptime.yml", []).append(seed_uptime)
            self._latest_uptime_success = seed_uptime
            self._group_last_completed_at[seed_uptime.concurrency_group] = seed_uptime.completed_at
            snap_started = initial_uptime_run_at + self.uptime_duration + dt.timedelta(seconds=5)
            seed_snap = SimRun(
                id=self._alloc_id(),
                workflow="status-data.yml",
                event="workflow_run",
                concurrency_group=self.workflow_meta["status-data.yml"]["group"],
                cancel_in_progress=False,
                timeout_minutes=self.workflow_meta["status-data.yml"]["timeout_minutes"],
                created_at=snap_started,
                queue_delay=dt.timedelta(0),
                duration=self.snapshot_duration,
                status="completed",
                conclusion="success",
                run_started_at=snap_started,
                completed_at=snap_started + self.snapshot_duration,
            )
            self.runs.append(seed_snap)
            self._runs_by_workflow.setdefault("status-data.yml", []).append(seed_snap)
            self._group_last_completed_at[seed_snap.concurrency_group] = seed_snap.completed_at
            self.published_snapshot = self._build_snapshot_payload(seed_uptime)

    def _alloc_id(self) -> int:
        rid = self.next_run_id
        self.next_run_id += 1
        return rid

    def _build_snapshot_payload(self, uptime_run: SimRun) -> dict:
        assert uptime_run.run_started_at is not None
        started_iso = watchdog.format_utc(uptime_run.run_started_at)
        checks = []
        for chk in ACTIVE_CHECKS:
            row = dict(self.current_check_state[chk["slug"]])
            checks.append(row)
        return {
            "schemaVersion": 2,
            "sourceSha": uptime_run.head_sha,
            "monitor": {
                "runId": uptime_run.id,
                "sourceSha": uptime_run.head_sha,
                "startedAt": started_iso,
            },
            "checks": checks,
        }

    def enqueue_run(
        self,
        workflow: str,
        event: str,
        created_at: dt.datetime,
        *,
        queue_delay: dt.timedelta | None = None,
        duration: dt.timedelta | None = None,
    ) -> SimRun:
        meta = self.workflow_meta[workflow]
        group = meta["group"]
        cancel_in_progress = meta["cancel_in_progress"]

        # GitHub Actions concurrency semantics:
        #   - cancel-in-progress: true cancels both active and queued runs in group.
        #   - cancel-in-progress: false keeps active run, keeps at most 1 pending queued run
        #     (superseding any previously queued pending run in the same group).
        if cancel_in_progress:
            for existing in list(self._open_runs):
                if existing.concurrency_group == group and existing.status in ("queued", "in_progress"):
                    existing.status = "completed"
                    existing.conclusion = "cancelled"
                    existing.completed_at = created_at
                    self._open_runs.remove(existing)
        else:
            for existing in list(self._open_runs):
                if existing.concurrency_group == group and existing.status == "queued":
                    existing.status = "completed"
                    existing.conclusion = "cancelled"
                    existing.completed_at = created_at
                    self._open_runs.remove(existing)

        if queue_delay is None:
            queue_delay = self.uptime_queue_delay if workflow == "uptime.yml" else self.snapshot_delay
        if duration is None:
            if workflow == "uptime.yml":
                duration = self.uptime_duration
            elif workflow == "status-data.yml":
                duration = self.snapshot_duration
            else:
                duration = dt.timedelta(minutes=2)

        fail_conclusion = None
        if workflow == "uptime.yml":
            minute_key = created_at.replace(second=0, microsecond=0)
            if minute_key in self.injected_uptime_hangs:
                # Simulate a hung check exceeding timeout-minutes (must be capped by timeout).
                duration = dt.timedelta(minutes=meta["timeout_minutes"] + 30)
                fail_conclusion = "timed_out"
            elif minute_key in self.injected_uptime_failures:
                fail_conclusion = "failure"

        run = SimRun(
            id=self._alloc_id(),
            workflow=workflow,
            event=event,
            concurrency_group=group,
            cancel_in_progress=cancel_in_progress,
            timeout_minutes=meta["timeout_minutes"],
            created_at=created_at,
            queue_delay=queue_delay,
            duration=duration,
            will_fail_conclusion=fail_conclusion,
        )
        self.runs.append(run)
        self._open_runs.append(run)
        self._runs_by_workflow.setdefault(workflow, []).append(run)
        return run

    def advance_runs_to(self, now: dt.datetime) -> None:
        """Advance queued and in-progress runs up to `now` obeying concurrency & timeouts."""
        self.now = now
        if not self._open_runs:
            return
        upptime_group = self.workflow_meta["uptime.yml"]["group"]
        snap_group = self.workflow_meta["status-data.yml"]["group"]
        site_group = self.workflow_meta["site.yml"]["group"]

        # Iterate until quiescent at `now` (completions can unblock queued runs or trigger workflow_run).
        changed = True
        while changed and self._open_runs:
            changed = False
            # 1. Start queued runs whose queue_delay elapsed and concurrency group is free.
            busy_groups = {
                r.concurrency_group for r in self._open_runs if r.status == "in_progress"
            }
            for run in sorted(self._open_runs, key=lambda r: (r.created_at, r.id)):
                if run.status != "queued":
                    continue
                ready_at = run.created_at + run.queue_delay
                if ready_at <= now and run.concurrency_group not in busy_groups:
                    run.status = "in_progress"
                    last_done = self._group_last_completed_at.get(run.concurrency_group)
                    run.run_started_at = max(ready_at, last_done) if last_done else ready_at
                    busy_groups.add(run.concurrency_group)
                    changed = True

            # Verify concurrency invariants while runs are active.
            active_upptime = 0
            active_snap = 0
            active_site = 0
            for r in self._open_runs:
                if r.status != "in_progress":
                    continue
                if r.concurrency_group == upptime_group:
                    active_upptime += 1
                elif r.concurrency_group == snap_group:
                    active_snap += 1
                elif r.concurrency_group == site_group:
                    active_site += 1
            if active_upptime > self.max_concurrent_upptime_writers:
                self.max_concurrent_upptime_writers = active_upptime
            if active_snap > self.max_concurrent_snapshot_writers:
                self.max_concurrent_snapshot_writers = active_snap
            if active_upptime and active_site:
                self.concurrent_site_and_uptime_overlap_seen = True

            # 2. Complete in-progress runs (bounding by timeout-minutes!).
            for run in sorted(list(self._open_runs), key=lambda r: (r.run_started_at or r.created_at, r.id)):
                if run.status != "in_progress":
                    continue
                assert run.run_started_at is not None
                timeout_cap = dt.timedelta(minutes=run.timeout_minutes)
                effective_duration = min(run.duration, timeout_cap)
                finish_at = run.run_started_at + effective_duration
                if finish_at <= now:
                    run.status = "completed"
                    run.completed_at = finish_at
                    prev_done = self._group_last_completed_at.get(run.concurrency_group)
                    if prev_done is None or finish_at > prev_done:
                        self._group_last_completed_at[run.concurrency_group] = finish_at
                    self._open_runs.remove(run)
                    if run.duration > timeout_cap:
                        run.conclusion = "timed_out"
                    elif run.will_fail_conclusion:
                        run.conclusion = run.will_fail_conclusion
                    else:
                        run.conclusion = "success"
                        self._apply_run_side_effects(run)
                    changed = True

    def _apply_run_side_effects(self, run: SimRun) -> None:
        assert run.run_started_at is not None and run.completed_at is not None
        upptime_group = self.workflow_meta["uptime.yml"]["group"]
        if run.concurrency_group == upptime_group:
            if self._active_upptime_writer_lock:
                self.corrupted_writes += 1
            self._active_upptime_writer_lock = True
            try:
                if run.workflow == "uptime.yml":
                    if (
                        self._latest_uptime_success is None
                        or (run.run_started_at, run.id)
                        > (self._latest_uptime_success.run_started_at, self._latest_uptime_success.id)
                    ):
                        self._latest_uptime_success = run
                    overrides = self.service_health_fn(run.run_started_at)
                    started_iso = watchdog.format_utc(run.run_started_at)
                    for chk in ACTIVE_CHECKS:
                        slug = chk["slug"]
                        self.current_check_state[slug]["status"] = overrides.get(slug, "up")
                        self.current_check_state[slug]["lastEvidenceAt"] = started_iso
                    self.history_write_log.append(
                        {
                            "run_id": run.id,
                            "workflow": run.workflow,
                            "started_at": run.run_started_at,
                            "completed_at": run.completed_at,
                        }
                    )
                    # Trigger status-data.yml via workflow_run unless dropped by fault injection.
                    if run.id not in self.dropped_snapshot_handoff_runs:
                        self.enqueue_run("status-data.yml", "workflow_run", run.completed_at)
                elif run.workflow in ("graphs.yml", "summary.yml", "response-time.yml"):
                    self.graph_write_log.append(
                        {
                            "run_id": run.id,
                            "workflow": run.workflow,
                            "started_at": run.run_started_at,
                            "completed_at": run.completed_at,
                        }
                    )
            finally:
                self._active_upptime_writer_lock = False
        elif run.workflow == "status-data.yml":
            latest_uptime = self.latest_successful_uptime_run()
            if latest_uptime is not None:
                self.published_snapshot = self._build_snapshot_payload(latest_uptime)

    def latest_successful_uptime_run(self) -> SimRun | None:
        return self._latest_uptime_success

    # --- API surface invoked by watchdog.GitHubActionsClient ---

    def api_list_runs(self, workflow: str, branch: str, *, per_page: int = 20) -> list[dict]:
        wf_runs = self._runs_by_workflow.get(workflow, ())
        matching = [
            r for r in wf_runs
            if r.head_branch == branch and r.created_at <= self.now
        ]
        matching.sort(key=lambda r: (r.created_at, r.id), reverse=True)
        return [r.to_api_dict() for r in matching[:per_page]]

    def api_dispatch_workflow(self, workflow: str, ref: str) -> int:
        self.post_attempts += 1
        minute_key = self.now.replace(second=0, microsecond=0)
        if minute_key in self.injected_post_failures:
            return self.injected_post_failures[minute_key]
        self.enqueue_run(workflow, "workflow_dispatch", self.now)
        return 204

    def api_dispatch_repository(self, event_type: str) -> int:
        self.post_attempts += 1
        minute_key = self.now.replace(second=0, microsecond=0)
        if minute_key in self.injected_post_failures:
            return self.injected_post_failures[minute_key]
        if event_type == "uptime":
            self.enqueue_run("uptime.yml", "repository_dispatch", self.now)
            return 204
        return 422

    # --- Main 24-hour / 288-slot simulation loop ---

    def run_24h(
        self,
        *,
        scheduled_uptime_times: set[dt.datetime],
        watchdogs: list[WatchdogSpec],
        extra_workflow_triggers: list[tuple[dt.datetime, str, str, dt.timedelta]] | None = None,
        duration_minutes: int = 1440,
    ) -> dict:
        """Step through `duration_minutes` (default 1440 = 288 five-minute slots)."""
        # Index exact-second scheduled triggers by their enclosing minute.
        scheduled_by_minute: dict[dt.datetime, list[dt.datetime]] = {}
        for ts in sorted(scheduled_uptime_times):
            key = ts.replace(second=0, microsecond=0)
            scheduled_by_minute.setdefault(key, []).append(ts)

        extra_by_minute: dict[dt.datetime, list[tuple[dt.datetime, str, str, dt.timedelta]]] = {}
        for ts, wf, ev, dur in (extra_workflow_triggers or []):
            key = ts.replace(second=0, microsecond=0)
            extra_by_minute.setdefault(key, []).append((ts, wf, ev, dur))

        opener = _SimAPIOpener(self)
        client = watchdog.GitHubActionsClient(
            watchdog.DEFAULT_REPO,
            token="placeholder_offline_token",
            opener=opener,
            sleeper=lambda _: None,
        )

        for minute_idx in range(duration_minutes):
            tick_time = self.start + dt.timedelta(minutes=minute_idx)
            # Advance to start of minute before firing events.
            self.advance_runs_to(tick_time)

            # 1. Fire any extra workflow triggers (e.g., graphs.yml, summary.yml, site.yml).
            for ts, wf, ev, dur in extra_by_minute.get(tick_time, []):
                self.advance_runs_to(ts)
                self.enqueue_run(wf, ev, ts, duration=dur)

            # 2. Fire any surviving GitHub Actions scheduled uptime.yml cron runs.
            for ts in scheduled_by_minute.get(tick_time, []):
                self.advance_runs_to(ts)
                # Scheduled cron starts immediately at its empirical start timestamp.
                self.enqueue_run("uptime.yml", "schedule", ts, queue_delay=dt.timedelta(0))

            # 3. Fire any enabled watchdogs scheduled on this minute.
            self.advance_runs_to(tick_time)
            for wd in watchdogs:
                if not wd.is_enabled(tick_time):
                    continue
                if tick_time.minute not in wd.cron_minutes:
                    continue
                runs_payload = client.list_workflow_runs("uptime.yml", "master", per_page=30)
                analysis = watchdog.analyze_workflow_runs(
                    runs_payload,
                    tick_time,
                    workflow="uptime.yml",
                    branch="master",
                    sla_minutes=wd.sla_minutes,
                    heal_after_minutes=wd.heal_after_minutes,
                    cooldown_minutes=wd.cooldown_minutes,
                )
                if analysis.should_dispatch:
                    if wd.dispatch_mode == "workflow_dispatch":
                        ok, detail = client.dispatch_workflow("uptime.yml", "master")
                    else:
                        ok, detail = client.dispatch_repository_event("uptime")
                    self.dispatch_events.append(
                        {
                            "watchdog": wd.name,
                            "at": tick_time,
                            "age_minutes": analysis.freshness.age_minutes,
                            "freshness_state": analysis.freshness.state,
                            "sla_breached": analysis.freshness.sla_breached,
                            "diagnosis": analysis.scheduler_diagnosis,
                            "ok": ok,
                            "detail": detail,
                        }
                    )
                    # Advance immediately so any co-scheduled second watchdog sees the queued run.
                    self.advance_runs_to(tick_time)
                else:
                    self.skipped_events.append(
                        {
                            "watchdog": wd.name,
                            "at": tick_time,
                            "reason": analysis.skip_reason,
                            "age_minutes": analysis.freshness.age_minutes,
                        }
                    )

                if wd.heal_snapshot:
                    snap_runs = client.list_workflow_runs("status-data.yml", "master", per_page=10)
                    lag = watchdog.evaluate_snapshot_lag(
                        analysis,
                        snap_runs,
                        tick_time,
                        branch="master",
                        cooldown_minutes=wd.cooldown_minutes,
                    )
                    if lag.should_dispatch:
                        ok, detail = client.dispatch_workflow("status-data.yml", "master")
                        self.snapshot_dispatch_events.append(
                            {
                                "watchdog": wd.name,
                                "at": tick_time,
                                "reason": lag.reason,
                                "ok": ok,
                                "detail": detail,
                            }
                        )
                        self.advance_runs_to(tick_time)

            # 4. Advance to end of minute (59s) and record live snapshot classification.
            end_of_minute = tick_time + dt.timedelta(seconds=59)
            self.advance_runs_to(end_of_minute)
            if self.published_snapshot is not None:
                cls = watchdog.classify_snapshot_incidents(self.published_snapshot, end_of_minute)
                self.classification_trace.append(
                    {
                        "at": end_of_minute,
                        "incident_class": cls.incident_class,
                        "monitoring_stale": cls.monitoring_stale,
                        "confirmed_service_outages": cls.confirmed_service_outages,
                        "confirmed_service_degraded": cls.confirmed_service_degraded,
                        "stale_outage_observations": cls.stale_outage_observations,
                        "missed_observations": cls.missed_observations,
                        "healthy_checks": cls.healthy_checks,
                        "monitor_age_minutes": cls.monitor_freshness.age_minutes if cls.monitor_freshness else None,
                    }
                )

        # Compute full-window inter-run gap summary across ALL successful Uptime CI runs.
        uptime_successes = sorted(
            [
                r for r in self.runs
                if r.workflow == "uptime.yml" and r.status == "completed" and r.conclusion == "success"
            ],
            key=lambda r: (r.run_started_at or r.created_at, r.id),
        )
        inter_run_gaps = [
            round(((b.run_started_at - a.run_started_at).total_seconds() / 60.0), 2)
            for a, b in zip(uptime_successes, uptime_successes[1:])
            if a.run_started_at and b.run_started_at
        ]
        # Include trailing gap from last successful run to end of 24h window.
        end_time = self.start + dt.timedelta(minutes=duration_minutes)
        trailing_gap = (
            round(((end_time - uptime_successes[-1].run_started_at).total_seconds() / 60.0), 2)
            if uptime_successes and uptime_successes[-1].run_started_at
            else float(duration_minutes)
        )
        all_gaps = inter_run_gaps + [trailing_gap]
        return {
            "total_slots": duration_minutes // 5,
            "scheduled_cron_runs": sum(1 for r in uptime_successes if r.event == "schedule" and r.created_at >= self.start),
            "watchdog_dispatches": len(self.dispatch_events),
            "watchdog_dispatches_ok": sum(1 for e in self.dispatch_events if e["ok"]),
            "snapshot_heal_dispatches": len(self.snapshot_dispatch_events),
            "completed_uptime_successes": len([r for r in uptime_successes if r.created_at >= self.start]),
            "inter_run_gaps_minutes": inter_run_gaps,
            "max_inter_run_gap_minutes": max(inter_run_gaps) if inter_run_gaps else None,
            "max_gap_including_tail_minutes": max(all_gaps) if all_gaps else None,
            "gaps_exceeding_20m_sla": sum(1 for g in inter_run_gaps if g > 20.0),
            "max_dispatch_trigger_age_minutes": max(
                (e["age_minutes"] for e in self.dispatch_events if e["age_minutes"] is not None),
                default=None,
            ),
            "min_dispatch_trigger_age_minutes": min(
                (e["age_minutes"] for e in self.dispatch_events if e["age_minutes"] is not None),
                default=None,
            ),
            "dispatches_exceeding_20m_sla": sum(
                1 for e in self.dispatch_events if e["age_minutes"] is not None and e["age_minutes"] > 20.0
            ),
            "stale_minutes": sum(1 for row in self.classification_trace if row["monitoring_stale"]),
            "max_concurrent_upptime_writers": self.max_concurrent_upptime_writers,
            "max_concurrent_snapshot_writers": self.max_concurrent_snapshot_writers,
            "corrupted_writes": self.corrupted_writes,
        }


# ---------------------------------------------------------------------------
# Test Suite 1: November 18, 2026 (#84) 288-Slot / 24h Replay
# ---------------------------------------------------------------------------

class Nov18DropoutAndFailoverSimulationTest(unittest.TestCase):
    """Replay the exact Nov 18 (#84) 3/288 cron-dropout incident and watchdog failover."""

    def test_nov18_baseline_without_watchdog_reproduces_multi_hour_gaps_with_zero_false_outages(self):
        """Baseline replay: 3 scheduled runs across 288 5-minute slots -> 8.6h gap, 0 false outages."""
        sim = GitHubActionsSimulator(
            NOV18_DAY_START,
            initial_uptime_run_at=NOV18_PRE_WINDOW_ANCHOR,
        )
        summary = sim.run_24h(
            scheduled_uptime_times=set(NOV18_SURVIVING_CRON_RUNS),
            watchdogs=[],
        )

        self.assertEqual(summary["total_slots"], 288)
        self.assertEqual(summary["scheduled_cron_runs"], 3)
        self.assertEqual(summary["watchdog_dispatches"], 0)
        # Reproduces the real Nov 18 multi-hour gaps: 471.2m (7h51m), 123.1m (2h03m), 515.5m (8h35m).
        self.assertEqual(summary["gaps_exceeding_20m_sla"], 3)
        self.assertGreater(summary["max_inter_run_gap_minutes"], 510.0)
        self.assertGreater(summary["stale_minutes"], 1300)

        # Strict separation invariant across ALL 1,440 simulated minutes:
        # Even with 98.96% cron dropout, ZERO false #60-#63 service outages and ZERO false green!
        stale_rows = [row for row in sim.classification_trace if row["monitoring_stale"]]
        self.assertGreater(len(stale_rows), 1300)
        for row in sim.classification_trace:
            self.assertEqual(row["confirmed_service_outages"], [])
            self.assertEqual(row["confirmed_service_degraded"], [])
            if row["monitoring_stale"]:
                self.assertEqual(row["incident_class"], "missed_observation")
                self.assertEqual(row["healthy_checks"], [])
                self.assertEqual(len(row["missed_observations"]), len(ACTIVE_CHECKS))
            else:
                self.assertEqual(row["incident_class"], "operational")
                self.assertEqual(len(row["healthy_checks"]), len(ACTIVE_CHECKS))

    def test_nov18_watchdog_failover_enforces_strict_20m_sla_across_all_288_slots(self):
        """With 5-min watchdog failover (Cloudflare Worker / systemd schedule), every dispatch triggers strictly <= 20m."""
        cf_minutes = parse_cron_minutes("4,9,14,19,24,29,34,39,44,49,54,59 * * * *")
        systemd_minutes = parse_cron_minutes("1-59/5 * * * *")

        # 1. Default heal_after=15m: mathematical guarantee that EVERY backup dispatch
        #    triggers strictly inside [15.0, 20.0] minutes (0 dispatches exceeding 20m SLA!).
        #    Note on sub-minute queue-delay boundary: when a surviving cron lands 17s after a
        #    5-min tick (Nov 18 09:51:17Z vs systemd :51), dispatch fires at 19m43s (<= 20m!),
        #    and 20s GitHub runner startup delay puts run_started_at at 20m03s (20.05m).
        for label, cron_minutes, max_expected_gap in (
            ("cloudflare_worker_5m", cf_minutes, 20.0),
            ("systemd_cron_5m", systemd_minutes, 20.34),
        ):
            with self.subTest(watchdog_schedule=label, heal_after=15):
                sim = GitHubActionsSimulator(
                    NOV18_DAY_START,
                    initial_uptime_run_at=NOV18_PRE_WINDOW_ANCHOR,
                )
                wd = WatchdogSpec(
                    name=label,
                    cron_minutes=cron_minutes,
                    sla_minutes=20,
                    heal_after_minutes=15,
                    cooldown_minutes=5,
                    heal_snapshot=True,
                )
                summary = sim.run_24h(
                    scheduled_uptime_times=set(NOV18_SURVIVING_CRON_RUNS),
                    watchdogs=[wd],
                )

                self.assertEqual(summary["total_slots"], 288)
                self.assertEqual(summary["scheduled_cron_runs"], 3)
                # Backup watchdog takes over cleanly across the 285 dropped cron slots.
                self.assertGreaterEqual(summary["watchdog_dispatches"], 70)
                self.assertLessEqual(summary["watchdog_dispatches"], 96)
                self.assertEqual(summary["watchdog_dispatches_ok"], summary["watchdog_dispatches"])

                # Core SLA proof #1: EVERY backup dispatch triggers strictly inside [15, 20] min!
                self.assertEqual(summary["dispatches_exceeding_20m_sla"], 0)
                self.assertGreaterEqual(summary["min_dispatch_trigger_age_minutes"], 15.0)
                self.assertLessEqual(summary["max_dispatch_trigger_age_minutes"], 20.0)
                # Core SLA proof #2: inter-run gap stays tightly bounded (<= 20m + queue_delay).
                self.assertLessEqual(summary["max_inter_run_gap_minutes"], max_expected_gap)
                self.assertLessEqual(summary["max_gap_including_tail_minutes"], max_expected_gap)
                # Single-writer concurrency invariant held throughout all 1,440 minutes.
                self.assertEqual(summary["max_concurrent_upptime_writers"], 1)
                self.assertEqual(summary["corrupted_writes"], 0)
                # Zero false service outages during 24h failover.
                for row in sim.classification_trace:
                    self.assertEqual(row["confirmed_service_outages"], [])

        # 2. With 1-minute queue-latency headroom (heal_after=14m) on EITHER single 5-min schedule,
        #    BOTH dispatch trigger age (<= 19m) AND inter-run run_started_at gap (<= 20.0m, 0 breaches)
        #    remain strictly inside the 20-minute SLA even with 60s GitHub runner startup delay!
        for label, cron_minutes in (("cloudflare_worker_5m", cf_minutes), ("systemd_cron_5m", systemd_minutes)):
            with self.subTest(watchdog_schedule=label, heal_after=14, queue_delay="60s"):
                sim = GitHubActionsSimulator(
                    NOV18_DAY_START,
                    initial_uptime_run_at=NOV18_PRE_WINDOW_ANCHOR,
                    uptime_queue_delay=dt.timedelta(seconds=60),
                )
                wd = WatchdogSpec(
                    name=f"{label}-headroom",
                    cron_minutes=cron_minutes,
                    sla_minutes=20,
                    heal_after_minutes=14,
                    cooldown_minutes=5,
                    heal_snapshot=True,
                )
                summary = sim.run_24h(
                    scheduled_uptime_times=set(NOV18_SURVIVING_CRON_RUNS),
                    watchdogs=[wd],
                )
                self.assertEqual(summary["dispatches_exceeding_20m_sla"], 0)
                self.assertLessEqual(summary["max_dispatch_trigger_age_minutes"], 19.0)
                self.assertEqual(summary["gaps_exceeding_20m_sla"], 0)
                self.assertLessEqual(summary["max_inter_run_gap_minutes"], 20.0)

    def test_nov18_dual_layer_ci_plus_external_watchdog_deduplicates_and_tightens_headroom(self):
        """Running in-repo CI watchdog (9,24,39,54) + external 5m watchdog causes zero double dispatches."""
        ci_doc = load_workflow_doc("freshness-watchdog.yml")
        ci_cron = ci_doc["on"]["schedule"][0]["cron"]
        ci_minutes = parse_cron_minutes(ci_cron)
        ext_minutes = parse_cron_minutes("1-59/5 * * * *")

        sim = GitHubActionsSimulator(
            NOV18_DAY_START,
            initial_uptime_run_at=NOV18_PRE_WINDOW_ANCHOR,
        )
        summary = sim.run_24h(
            scheduled_uptime_times=set(NOV18_SURVIVING_CRON_RUNS),
            watchdogs=[
                WatchdogSpec(name="external-systemd-5m", cron_minutes=ext_minutes),
                WatchdogSpec(name="ci-watchdog-15m", cron_minutes=ci_minutes),
            ],
        )

        self.assertEqual(summary["dispatches_exceeding_20m_sla"], 0)
        self.assertEqual(summary["gaps_exceeding_20m_sla"], 0)
        self.assertLessEqual(summary["max_dispatch_trigger_age_minutes"], 20.0)
        self.assertLessEqual(summary["max_inter_run_gap_minutes"], 20.0)

        # Verify cooldown/active-run deduplication: NO two backup dispatches ever occur within 5 minutes!
        dispatch_times = [e["at"] for e in sim.dispatch_events]
        for prev, curr in zip(dispatch_times, dispatch_times[1:]):
            self.assertGreaterEqual(
                (curr - prev).total_seconds(),
                5 * 60,
                f"Duplicate dispatch within cooldown window: {prev} -> {curr}",
            )
        # Confirm both watchdogs participated or cleanly deferred via skip_reason.
        skip_reasons = {e["reason"] for e in sim.skipped_events}
        self.assertIn("within_heal_threshold", skip_reasons)

    def test_nov18_ci_watchdog_alone_bounds_multi_hour_gaps_honestly(self):
        """Quantifies the in-repo 15-min CI watchdog alone: slashes 515m gap to <=30m (why 5m external is needed for <=20m)."""
        ci_doc = load_workflow_doc("freshness-watchdog.yml")
        ci_minutes = parse_cron_minutes(ci_doc["on"]["schedule"][0]["cron"])
        sim = GitHubActionsSimulator(
            NOV18_DAY_START,
            initial_uptime_run_at=NOV18_PRE_WINDOW_ANCHOR,
        )
        summary = sim.run_24h(
            scheduled_uptime_times=set(NOV18_SURVIVING_CRON_RUNS),
            watchdogs=[WatchdogSpec(name="ci-watchdog-15m", cron_minutes=ci_minutes)],
        )
        # 15-min cadence + 15-min heal threshold bounds worst-case gap to <= 30m (vs 515.5m without watchdog).
        self.assertLessEqual(summary["max_inter_run_gap_minutes"], 31.0)
        self.assertGreater(summary["watchdog_dispatches"], 40)
        self.assertEqual(summary["max_concurrent_upptime_writers"], 1)

    def test_healthy_288_slot_cadence_triggers_zero_watchdog_dispatches(self):
        """When GitHub's 2-59/5 cron runs normally across all 288 slots, watchdog sends 0 dispatches."""
        uptime_doc = load_workflow_doc("uptime.yml")
        cron_minutes = parse_cron_minutes(uptime_doc["on"]["schedule"][0]["cron"])
        all_288_slots = {
            NOV18_DAY_START + dt.timedelta(minutes=m)
            for m in range(1440)
            if (NOV18_DAY_START + dt.timedelta(minutes=m)).minute in cron_minutes
        }
        self.assertEqual(len(all_288_slots), 288)

        sim = GitHubActionsSimulator(
            NOV18_DAY_START,
            initial_uptime_run_at=NOV18_PRE_WINDOW_ANCHOR,
        )
        summary = sim.run_24h(
            scheduled_uptime_times=all_288_slots,
            watchdogs=[
                WatchdogSpec(name="cf-worker-5m", cron_minutes=parse_cron_minutes("4-59/5 * * * *")),
                WatchdogSpec(name="systemd-5m", cron_minutes=parse_cron_minutes("1-59/5 * * * *")),
                WatchdogSpec(name="ci-watchdog-15m", cron_minutes=parse_cron_minutes("9,24,39,54 * * * *")),
            ],
        )

        self.assertEqual(summary["scheduled_cron_runs"], 288)
        self.assertEqual(summary["watchdog_dispatches"], 0)
        self.assertEqual(summary["snapshot_heal_dispatches"], 0)
        self.assertEqual(summary["gaps_exceeding_20m_sla"], 0)
        self.assertEqual(summary["max_inter_run_gap_minutes"], 5.0)
        self.assertEqual(summary["stale_minutes"], 0)

    def test_intermittent_scheduler_outage_and_cron_recovery_bursts_seamless_handback(self):
        """Alternating cron blackouts, partial flaky bursts (25% delivery), and healthy recovery windows hand back cleanly."""
        uptime_minutes = parse_cron_minutes(load_workflow_doc("uptime.yml")["on"]["schedule"][0]["cron"])
        # 24h schedule divided into 4 regimes:
        #   00:00-06:00 (72 slots): 100% cron blackout -> watchdog carries full load
        #   06:00-12:00 (72 slots): 100% healthy cron recovery burst -> watchdog immediately yields (0 dispatches)
        #   12:00-18:00 (72 slots): flaky 1-in-4 cron (20m raw cadence with jitter) -> watchdog fills gaps
        #   18:00-24:00 (72 slots): 100% healthy cron recovery -> 0 dispatches
        scheduled_slots: set[dt.datetime] = set()
        flaky_counter = 0
        for m in range(1440):
            ts = NOV18_DAY_START + dt.timedelta(minutes=m)
            if ts.minute not in uptime_minutes:
                continue
            hour = ts.hour
            if 6 <= hour < 12 or 18 <= hour < 24:
                scheduled_slots.add(ts)
            elif 12 <= hour < 18:
                flaky_counter += 1
                if flaky_counter % 5 == 0:  # 1-in-5 slots (25m raw gaps -> needs watchdog heal!)
                    scheduled_slots.add(ts)

        sim = GitHubActionsSimulator(
            NOV18_DAY_START,
            initial_uptime_run_at=NOV18_PRE_WINDOW_ANCHOR,
        )
        summary = sim.run_24h(
            scheduled_uptime_times=scheduled_slots,
            watchdogs=[
                WatchdogSpec(name="systemd-offset-1", cron_minutes=parse_cron_minutes("1-59/5 * * * *")),
                WatchdogSpec(name="cf-offset-4", cron_minutes=parse_cron_minutes("4-59/5 * * * *")),
            ],
        )

        # SLA held strictly across every regime transition.
        self.assertEqual(summary["dispatches_exceeding_20m_sla"], 0)
        self.assertEqual(summary["gaps_exceeding_20m_sla"], 0)
        self.assertLessEqual(summary["max_dispatch_trigger_age_minutes"], 18.0)
        self.assertLessEqual(summary["max_inter_run_gap_minutes"], 18.5)
        self.assertEqual(summary["stale_minutes"], 0)
        self.assertEqual(summary["max_concurrent_upptime_writers"], 1)

        # Watchdog MUST emit 0 dispatches inside the two healthy recovery windows (06:15-12:00 & 18:15-24:00)!
        recovery_dispatches = [
            e for e in sim.dispatch_events
            if (6 <= e["at"].hour < 12 and not (e["at"].hour == 6 and e["at"].minute < 15))
            or (18 <= e["at"].hour < 24 and not (e["at"].hour == 18 and e["at"].minute < 15))
        ]
        self.assertEqual(recovery_dispatches, [])
        # Watchdog MUST have healed during both the 00-06 blackout AND the 12-18 flaky regime.
        blackout_dispatches = [e for e in sim.dispatch_events if 0 <= e["at"].hour < 6]
        flaky_dispatches = [e for e in sim.dispatch_events if 12 <= e["at"].hour < 18]
        self.assertGreaterEqual(len(blackout_dispatches), 18)
        self.assertGreaterEqual(len(flaky_dispatches), 10)


# ---------------------------------------------------------------------------
# Test Suite 2: Exhaustive Phase Sweep & 100% Cron Blackout Proof
# ---------------------------------------------------------------------------

class PhaseSweepAndTotalBlackoutSLATest(unittest.TestCase):
    """Prove mathematical <= 20-minute trigger SLA across all phase offsets and 0/288 blackouts."""

    def test_total_0_of_288_cron_blackout_across_all_5_phase_offsets(self):
        """Even with 0/288 GitHub cron runs for 24h, every phase offset (0..4) dispatches strictly <= 20m."""
        cf_minutes = parse_cron_minutes("4,9,14,19,24,29,34,39,44,49,54,59 * * * *")
        systemd_minutes = parse_cron_minutes("1-59/5 * * * *")

        for schedule_name, wd_minutes in (("cf_4_59_5", cf_minutes), ("systemd_1_59_5", systemd_minutes)):
            for offset_min in range(5):
                with self.subTest(schedule=schedule_name, start_phase_minute=offset_min):
                    anchor = NOV18_DAY_START - dt.timedelta(minutes=5 - offset_min)
                    sim = GitHubActionsSimulator(
                        NOV18_DAY_START,
                        initial_uptime_run_at=anchor,
                        uptime_queue_delay=dt.timedelta(seconds=20),
                        uptime_duration=dt.timedelta(seconds=40),
                    )
                    summary = sim.run_24h(
                        scheduled_uptime_times=set(),  # 100% GitHub cron blackout (0/288)
                        watchdogs=[WatchdogSpec(name=schedule_name, cron_minutes=wd_minutes)],
                    )
                    self.assertEqual(summary["scheduled_cron_runs"], 0)
                    self.assertEqual(summary["dispatches_exceeding_20m_sla"], 0)
                    self.assertLessEqual(summary["max_dispatch_trigger_age_minutes"], 20.0)
                    self.assertGreaterEqual(summary["min_dispatch_trigger_age_minutes"], 15.0)
                    self.assertEqual(summary["gaps_exceeding_20m_sla"], 0)
                    self.assertLessEqual(summary["max_inter_run_gap_minutes"], 20.0)

    def test_dual_offset_external_watchdogs_guarantee_18m_dispatch_and_zero_stale_minutes(self):
        """Offset pair (systemd :01/5 + Cloudflare :04/5) caps max tick interval to 3m -> <=18m dispatch, 0 stale min."""
        sim = GitHubActionsSimulator(
            NOV18_DAY_START,
            initial_uptime_run_at=NOV18_PRE_WINDOW_ANCHOR,
            uptime_queue_delay=dt.timedelta(seconds=20),
            uptime_duration=dt.timedelta(seconds=40),
        )
        summary = sim.run_24h(
            scheduled_uptime_times=set(NOV18_SURVIVING_CRON_RUNS),
            watchdogs=[
                WatchdogSpec(name="systemd-offset-1", cron_minutes=parse_cron_minutes("1-59/5 * * * *")),
                WatchdogSpec(name="cf-offset-4", cron_minutes=parse_cron_minutes("4-59/5 * * * *")),
            ],
        )
        self.assertEqual(summary["dispatches_exceeding_20m_sla"], 0)
        self.assertLessEqual(summary["max_dispatch_trigger_age_minutes"], 18.0)
        self.assertLessEqual(summary["max_inter_run_gap_minutes"], 18.5)
        # Even end-to-end published snapshot age stays fresh on EVERY single minute of the 24h day!
        self.assertEqual(summary["stale_minutes"], 0)

    def test_repository_dispatch_failover_mode_also_satisfies_20m_sla(self):
        """Watchdog in repository_dispatch mode (matching uptime.yml event_type=uptime) satisfies <= 20m SLA."""
        sim = GitHubActionsSimulator(
            NOV18_DAY_START,
            initial_uptime_run_at=NOV18_PRE_WINDOW_ANCHOR,
        )
        summary = sim.run_24h(
            scheduled_uptime_times=set(NOV18_SURVIVING_CRON_RUNS),
            watchdogs=[
                WatchdogSpec(
                    name="repo-dispatch-5m",
                    cron_minutes=parse_cron_minutes("4-59/5 * * * *"),
                    dispatch_mode="repository_dispatch",
                )
            ],
        )
        self.assertEqual(summary["dispatches_exceeding_20m_sla"], 0)
        self.assertEqual(summary["gaps_exceeding_20m_sla"], 0)
        repo_runs = [r for r in sim.runs if r.event == "repository_dispatch" and r.workflow == "uptime.yml"]
        self.assertEqual(len(repo_runs), summary["watchdog_dispatches"])


# ---------------------------------------------------------------------------
# Test Suite 3: Partial Outage / Recovery Bursts & Outage vs Missed-Slot Separation
# ---------------------------------------------------------------------------

class OutageBurstAndTaxonomySeparationTest(unittest.TestCase):
    """Prove zero false #60-#63 outage alerts and zero false green freshness across bursts & gaps."""

    def test_nov18_tunnel_outage_into_5h51m_dropout_transitions_from_outage_to_stale_outage(self):
        """Exact Nov 18 01:57 -> 07:48 pathology: fresh tunnel outage becomes stale_outage (not confirmed fresh) after 20m."""
        t0 = NOV18_TUNNEL_INCIDENT_ANCHOR  # 2026-11-18T01:57:25Z
        initial_statuses = {slug: "down" for slug in TUNNEL_SLUGS}
        for slug in EXTERNAL_SLUGS:
            initial_statuses[slug] = "up"

        # Tunnel services recover at 04:30Z (unobserved until 07:48:13Z without watchdog).
        def health_at(t: dt.datetime) -> dict[str, str]:
            if t < dt.datetime(2026, 11, 18, 4, 30, 0, tzinfo=dt.timezone.utc):
                return {slug: "down" for slug in TUNNEL_SLUGS}
            return {}

        sim = GitHubActionsSimulator(
            dt.datetime(2026, 11, 18, 2, 0, 0, tzinfo=dt.timezone.utc),
            initial_uptime_run_at=t0,
            initial_check_statuses=initial_statuses,
            service_health_fn=health_at,
        )
        # Replay 8 hours (02:00Z -> 10:00Z) with only the 07:48:13Z and 09:51:17Z scheduled runs.
        sim.run_24h(
            scheduled_uptime_times={
                dt.datetime(2026, 11, 18, 7, 48, 13, tzinfo=dt.timezone.utc),
                dt.datetime(2026, 11, 18, 9, 51, 17, tzinfo=dt.timezone.utc),
            },
            watchdogs=[],
            duration_minutes=480,
        )

        # Phase A: 02:00Z..02:16Z (within 20m of 01:57:25Z) -> confirmed fresh #60-#63 service_outage.
        fresh_outage_rows = [
            row for row in sim.classification_trace
            if row["at"] <= dt.datetime(2026, 11, 18, 2, 17, 25, tzinfo=dt.timezone.utc)
        ]
        self.assertGreaterEqual(len(fresh_outage_rows), 16)
        for row in fresh_outage_rows:
            self.assertEqual(row["incident_class"], "service_outage")
            self.assertFalse(row["monitoring_stale"])
            self.assertEqual(set(row["confirmed_service_outages"]), set(TUNNEL_SLUGS))
            self.assertEqual(set(row["healthy_checks"]), set(EXTERNAL_SLUGS))
            self.assertEqual(row["missed_observations"], [])

        # Phase B: 02:18Z..07:47Z (>20m stale gap) -> stale_outage + missed_observation (ZERO fresh confirmation, ZERO false green!).
        stale_gap_rows = [
            row for row in sim.classification_trace
            if dt.datetime(2026, 11, 18, 2, 18, 0, tzinfo=dt.timezone.utc)
            <= row["at"]
            < dt.datetime(2026, 11, 18, 7, 48, 0, tzinfo=dt.timezone.utc)
        ]
        self.assertGreater(len(stale_gap_rows), 320)
        for row in stale_gap_rows:
            self.assertEqual(row["incident_class"], "missed_observation")
            self.assertTrue(row["monitoring_stale"])
            self.assertEqual(row["confirmed_service_outages"], [])
            self.assertEqual(set(row["stale_outage_observations"]), set(TUNNEL_SLUGS))
            self.assertEqual(set(row["missed_observations"]), set(EXTERNAL_SLUGS))
            self.assertEqual(row["healthy_checks"], [])

        # Phase C: 07:50Z..08:08Z (fresh after 07:48:13Z recovery probe) -> all 18 operational!
        recovered_rows = [
            row for row in sim.classification_trace
            if dt.datetime(2026, 11, 18, 7, 50, 0, tzinfo=dt.timezone.utc)
            <= row["at"]
            <= dt.datetime(2026, 11, 18, 8, 8, 0, tzinfo=dt.timezone.utc)
        ]
        self.assertGreaterEqual(len(recovered_rows), 15)
        for row in recovered_rows:
            self.assertEqual(row["incident_class"], "operational")
            self.assertFalse(row["monitoring_stale"])
            self.assertEqual(len(row["healthy_checks"]), len(ACTIVE_CHECKS))
            self.assertEqual(row["confirmed_service_outages"], [])

    def test_24h_partial_outage_degraded_and_staggered_recovery_bursts_under_cron_dropout(self):
        """288-slot composite burst: 9router+tele-proxy outage, grafana degradation, staggered recovery, and watchdog failover."""
        router_slugs = [c["slug"] for c in ACTIVE_CHECKS if c["group"] == "9router"]
        tele_slugs = [c["slug"] for c in ACTIVE_CHECKS if c["group"] == "tele-proxy"]
        grafana_slugs = [c["slug"] for c in ACTIVE_CHECKS if c["group"] == "grafana"]

        t_outage_start = NOV18_DAY_START + dt.timedelta(hours=4)     # 04:00Z
        t_tele_recover = NOV18_DAY_START + dt.timedelta(hours=6)     # 06:00Z
        t_router_recover = NOV18_DAY_START + dt.timedelta(hours=7)   # 07:00Z
        t_grafana_deg_end = NOV18_DAY_START + dt.timedelta(hours=8)  # 08:00Z
        t_second_burst_s = NOV18_DAY_START + dt.timedelta(hours=16)  # 16:00Z
        t_second_burst_e = NOV18_DAY_START + dt.timedelta(hours=17, minutes=30)

        def health_schedule(t: dt.datetime) -> dict[str, str]:
            state: dict[str, str] = {}
            if t_outage_start <= t < t_router_recover:
                for slug in router_slugs:
                    state[slug] = "down"
            if t_outage_start <= t < t_tele_recover:
                for slug in tele_slugs:
                    state[slug] = "down"
            if t_tele_recover <= t < t_grafana_deg_end:
                for slug in grafana_slugs:
                    state[slug] = "degraded"
            if t_second_burst_s <= t < t_second_burst_e:
                state["langfuse-readiness"] = "down"
            return state

        # Only 3 scheduled crons + transient watchdog POST 503 at 12:19Z + dropped snapshot handoff + 1 hung Uptime CI run.
        sim = GitHubActionsSimulator(
            NOV18_DAY_START,
            initial_uptime_run_at=NOV18_PRE_WINDOW_ANCHOR,
            service_health_fn=health_schedule,
            injected_post_failures={
                dt.datetime(2026, 11, 18, 12, 19, 0, tzinfo=dt.timezone.utc): 503,
            },
            injected_uptime_hangs={
                dt.datetime(2026, 11, 18, 10, 0, 0, tzinfo=dt.timezone.utc),
            },
        )
        # Drop the workflow_run snapshot handoff for one early watchdog-dispatched run to test --heal-snapshot.
        sim.dropped_snapshot_handoff_runs.add(1002)

        # Dual offset 5-min watchdogs keep freshness <= 18m even through outage bursts & fault injection.
        summary = sim.run_24h(
            scheduled_uptime_times=set(NOV18_SURVIVING_CRON_RUNS),
            watchdogs=[
                WatchdogSpec(name="systemd-offset-1", cron_minutes=parse_cron_minutes("1-59/5 * * * *")),
                WatchdogSpec(name="cf-offset-4", cron_minutes=parse_cron_minutes("4-59/5 * * * *")),
            ],
        )

        # Verify SLA held across the full 24h even with injected 503 POST failure and snapshot handoff drop.
        self.assertEqual(summary["dispatches_exceeding_20m_sla"], 0)
        self.assertEqual(summary["gaps_exceeding_20m_sla"], 0)
        # Snapshot lag self-healing triggered when workflow_run handoff dropped!
        self.assertGreaterEqual(summary["snapshot_heal_dispatches"], 1)

        # Verify outage detection and exact recovery class transitions:
        def classes_between(h1: int, m1: int, h2: int, m2: int) -> set[str]:
            lo = NOV18_DAY_START + dt.timedelta(hours=h1, minutes=m1)
            hi = NOV18_DAY_START + dt.timedelta(hours=h2, minutes=m2)
            return {r["incident_class"] for r in sim.classification_trace if lo <= r["at"] <= hi}

        # 00:30..03:55 -> strictly operational (no false outages during 4h cron blackout!)
        self.assertEqual(classes_between(0, 30, 3, 55), {"operational"})
        # 04:25..05:55 -> strictly service_outage (9router + tele-proxy confirmed down)
        self.assertEqual(classes_between(4, 25, 5, 55), {"service_outage"})
        rows_500 = [r for r in sim.classification_trace if r["at"] == NOV18_DAY_START + dt.timedelta(hours=5, seconds=59)]
        self.assertEqual(set(rows_500[0]["confirmed_service_outages"]), set(router_slugs + tele_slugs))
        # 07:25..07:55 -> 9router & tele-proxy recovered, grafana degraded -> strictly service_degraded!
        self.assertEqual(classes_between(7, 25, 7, 55), {"service_degraded"})
        # 08:25..15:55 -> fully recovered -> operational (zero false outages!)
        self.assertEqual(classes_between(8, 25, 15, 55), {"operational"})
        # 16:25..17:20 -> second targeted outage on langfuse-readiness -> service_outage
        self.assertEqual(classes_between(16, 25, 17, 20), {"service_outage"})
        rows_1700 = [r for r in sim.classification_trace if r["at"] == NOV18_DAY_START + dt.timedelta(hours=17, seconds=59)]
        self.assertEqual(rows_1700[0]["confirmed_service_outages"], ["langfuse-readiness"])
        # 18:00..23:55 -> recovered -> operational!
        self.assertEqual(classes_between(18, 0, 23, 55), {"operational"})

        # Verify the injected 503 POST was attempted AT MOST ONCE at 12:19Z (never retried inside same tick).
        failed_dispatches = [e for e in sim.dispatch_events if not e["ok"]]
        self.assertLessEqual(len(failed_dispatches), 1)

    def test_python_and_js_taxonomy_and_worker_decision_parity(self):
        """Cross-verify 100% parity between Python freshness_watchdog.py and JS uptime-bars.js + worker.js."""
        node = shutil.which("node")
        if not node:
            self.skipTest("node runtime unavailable")

        now = dt.datetime(2026, 11, 18, 12, 0, 0, tzinfo=dt.timezone.utc)
        snapshot_cases = [
            # 1. Fresh operational
            {
                "name": "fresh_operational",
                "checks": [
                    {"slug": "vnibb-dashboard", "name": "VNIBB", "group": "vnibb", "status": "up", "lastEvidenceAt": "2026-11-18T11:55:00Z"},
                    {"slug": "9-router-api-health", "name": "9Router", "group": "9router", "status": "up", "lastEvidenceAt": "2026-11-18T11:40:00Z"},
                ],
            },
            # 2. Pure missed observation (Nov 18 8.6h gap, all checks last known up)
            {
                "name": "nov18_missed_observation",
                "checks": [
                    {"slug": "vnibb-dashboard", "name": "VNIBB", "group": "vnibb", "status": "up", "lastEvidenceAt": "2026-11-18T03:24:00Z"},
                    {"slug": "langfuse-readiness", "name": "Langfuse", "group": "langfuse", "status": "up", "lastEvidenceAt": "2026-11-18T03:24:00Z"},
                ],
            },
            # 3. Confirmed fresh #60-#63 service outage
            {
                "name": "confirmed_service_outage",
                "checks": [
                    {"slug": "9-router-api-health", "name": "9Router", "group": "9router", "status": "down", "lastEvidenceAt": "2026-11-18T11:57:00Z"},
                    {"slug": "vnibb-dashboard", "name": "VNIBB", "group": "vnibb", "status": "up", "lastEvidenceAt": "2026-11-18T11:57:00Z"},
                ],
            },
            # 4. Stale outage (Nov 18 01:57 tunnel outage observed 3 hours later)
            {
                "name": "stale_outage_only",
                "checks": [
                    {"slug": "9-router-api-health", "name": "9Router", "group": "9router", "status": "down", "lastEvidenceAt": "2026-11-18T09:00:00Z"},
                    {"slug": "vnibb-dashboard", "name": "VNIBB", "group": "vnibb", "status": "up", "lastEvidenceAt": "2026-11-18T09:00:00Z"},
                ],
            },
            # 5. Mixed fresh outage + stale check + pending check
            {
                "name": "mixed_non_conflated",
                "checks": [
                    {"slug": "tele-proxy-api-health", "name": "Tele", "group": "tele-proxy", "status": "down", "lastEvidenceAt": "2026-11-18T11:58:00Z"},
                    {"slug": "grafana-api-health", "name": "Grafana", "group": "grafana", "status": "up", "lastEvidenceAt": "2026-11-18T11:00:00Z"},
                    {"slug": "langfuse-liveness", "name": "Langfuse", "group": "langfuse", "status": "down", "lastEvidenceAt": "2026-11-18T11:00:00Z"},
                    {"slug": "chords-lab", "name": "Chords", "group": "other-projects", "status": "unknown", "lastEvidenceAt": None},
                ],
            },
            # 6. Exact 20m01s stale boundary
            {
                "name": "boundary_20m01s",
                "checks": [
                    {"slug": "gampo-simulator", "name": "Gampo", "group": "gampo", "status": "up", "lastEvidenceAt": "2026-11-18T11:39:59Z"},
                ],
            },
        ]

        worker_run_cases = [
            # Fresh (7m) -> skip
            [{"id": 1, "event": "schedule", "status": "completed", "conclusion": "success", "head_branch": "master", "created_at": "2026-11-18T11:53:00Z", "run_started_at": "2026-11-18T11:53:00Z", "updated_at": "2026-11-18T11:54:00Z"}],
            # Approaching SLA (17m) -> dispatch
            [{"id": 2, "event": "schedule", "status": "completed", "conclusion": "success", "head_branch": "master", "created_at": "2026-11-18T11:43:00Z", "run_started_at": "2026-11-18T11:43:00Z", "updated_at": "2026-11-18T11:44:00Z"}],
            # Active run in progress despite 2h stale -> skip
            [
                {"id": 4, "event": "workflow_dispatch", "status": "in_progress", "conclusion": None, "head_branch": "master", "created_at": "2026-11-18T11:59:00Z", "run_started_at": "2026-11-18T11:59:10Z", "updated_at": "2026-11-18T11:59:10Z"},
                {"id": 3, "event": "schedule", "status": "completed", "conclusion": "success", "head_branch": "master", "created_at": "2026-11-18T10:00:00Z", "run_started_at": "2026-11-18T10:00:00Z", "updated_at": "2026-11-18T10:01:00Z"},
            ],
            # Cooldown active (3m ago failed dispatch) -> skip
            [
                {"id": 6, "event": "workflow_dispatch", "status": "completed", "conclusion": "failure", "head_branch": "master", "created_at": "2026-11-18T11:57:00Z", "run_started_at": "2026-11-18T11:57:10Z", "updated_at": "2026-11-18T11:57:40Z"},
                {"id": 5, "event": "schedule", "status": "completed", "conclusion": "success", "head_branch": "master", "created_at": "2026-11-18T10:00:00Z", "run_started_at": "2026-11-18T10:00:00Z", "updated_at": "2026-11-18T10:01:00Z"},
            ],
            # Nov 18 8.6h stale -> dispatch
            [{"id": 7, "event": "schedule", "status": "completed", "conclusion": "success", "head_branch": "master", "created_at": "2026-11-18T03:24:00Z", "run_started_at": "2026-11-18T03:24:00Z", "updated_at": "2026-11-18T03:25:00Z"}],
        ]

        js_script = """
        import { createRequire } from 'node:module';
        import { evaluateWorkerAction } from './examples/heartbeat/cloudflare-worker/worker.js';
        const require = createRequire(import.meta.url);
        const bars = require('./assets/uptime-bars.js');
        const payload = JSON.parse(process.argv[1]);
        const now = new Date(payload.now);
        const snapResults = payload.snapshots.map((item) => ({
          name: item.name,
          summary: bars.freshnessSummary(item.checks, now),
          checks: item.checks.map((c) => bars.classifyObservation(c, now)),
        }));
        const workerResults = payload.workerRuns.map((runs) =>
          evaluateWorkerAction(runs, now.getTime(), { branch: 'master', healAfterMinutes: 15, cooldownMinutes: 5 })
        );
        console.log(JSON.stringify({ snapResults, workerResults }));
        """
        proc = subprocess.run(
            [
                node,
                "--input-type=module",
                "-e",
                js_script,
                json.dumps(
                    {
                        "now": watchdog.format_utc(now),
                        "snapshots": snapshot_cases,
                        "workerRuns": worker_run_cases,
                    }
                ),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        js_out = json.loads(proc.stdout)

        # Compare every snapshot classification field-by-field between Python and JS.
        for case, js_res in zip(snapshot_cases, js_out["snapResults"]):
            py_res = watchdog.classify_snapshot_incidents(
                {"schemaVersion": 2, "sourceSha": "a" * 40, "checks": case["checks"]},
                now,
            )
            self.assertEqual(py_res.incident_class.replace("_", "-"), js_res["summary"]["incidentClass"], case["name"])
            self.assertEqual(len(py_res.confirmed_service_outages), js_res["summary"]["confirmedOutages"], case["name"])
            self.assertEqual(len(py_res.confirmed_service_degraded), js_res["summary"]["confirmedDegraded"], case["name"])
            self.assertEqual(len(py_res.stale_outage_observations), js_res["summary"]["staleOutages"], case["name"])
            self.assertEqual(len(py_res.missed_observations), js_res["summary"]["missedObservations"], case["name"])
            self.assertEqual(len(py_res.pending_observations), js_res["summary"]["pendingObservations"], case["name"])
            for py_chk, js_chk in zip(py_res.checks, js_res["checks"]):
                self.assertEqual(py_chk.kind.replace("_", "-"), js_chk["kind"], case["name"])
                self.assertEqual(py_chk.freshness, js_chk["freshness"], case["name"])
                self.assertEqual(py_chk.missed_slots, js_chk["missedSlots"], case["name"])

        # Compare every Cloudflare Worker dispatch decision against Python watchdog.analyze_workflow_runs.
        for runs, js_dec in zip(worker_run_cases, js_out["workerResults"]):
            py_analysis = watchdog.analyze_workflow_runs(runs, now)
            self.assertEqual(py_analysis.should_dispatch, js_dec["action"] == "dispatch")


# ---------------------------------------------------------------------------
# Test Suite 4: Concurrency Locks, Anti-Lockup Timeouts, & Idempotent Writes
# ---------------------------------------------------------------------------

class ConcurrencyLocksAndIdempotentStateTest(unittest.TestCase):
    """Prove overlapping runs cannot corrupt history, graphs, dispatch state, or snapshots."""

    def test_workflow_concurrency_locks_serialize_upptime_writers_and_isolate_site_builds(self):
        """Simultaneous Uptime/Response-Time/Summary/Graphs/Site storms serialize git writers & never block Uptime on Site."""
        # Schedule a collision storm:
        #   - 00:17Z: Summary CI (3m) + Uptime CI cron
        #   - 00:37Z: Graphs CI (5m) + Uptime CI cron
        #   - 01:43Z: Slow Static Site CI build (18m!) overlapping 3 Uptime CI slots
        #   - 03:02Z: Hung Uptime CI run (exceeds 10m timeout-minutes) -> must terminate at 10m, NOT 360m!
        #   - 23:23Z: Response Time CI (4m) + Uptime CI cron
        uptime_minutes = parse_cron_minutes(load_workflow_doc("uptime.yml")["on"]["schedule"][0]["cron"])
        cron_slots = {
            NOV18_DAY_START + dt.timedelta(minutes=m)
            for m in range(1440)
            if (NOV18_DAY_START + dt.timedelta(minutes=m)).minute in uptime_minutes
        }
        hung_slot = dt.datetime(2026, 11, 18, 3, 2, 0, tzinfo=dt.timezone.utc)
        extra_triggers = [
            (dt.datetime(2026, 11, 18, 0, 17, 0, tzinfo=dt.timezone.utc), "summary.yml", "schedule", dt.timedelta(minutes=3)),
            (dt.datetime(2026, 11, 18, 0, 37, 0, tzinfo=dt.timezone.utc), "graphs.yml", "schedule", dt.timedelta(minutes=5)),
            (dt.datetime(2026, 11, 18, 1, 43, 0, tzinfo=dt.timezone.utc), "site.yml", "schedule", dt.timedelta(minutes=18)),
            (dt.datetime(2026, 11, 18, 23, 23, 0, tzinfo=dt.timezone.utc), "response-time.yml", "schedule", dt.timedelta(minutes=4)),
            # Deliberately fire a redundant manual dispatch right on top of a running Uptime CI slot.
            (dt.datetime(2026, 11, 18, 0, 37, 10, tzinfo=dt.timezone.utc), "uptime.yml", "workflow_dispatch", dt.timedelta(seconds=40)),
        ]

        sim = GitHubActionsSimulator(
            NOV18_DAY_START,
            initial_uptime_run_at=NOV18_PRE_WINDOW_ANCHOR,
            injected_uptime_hangs={hung_slot},
        )
        summary = sim.run_24h(
            scheduled_uptime_times=cron_slots,
            watchdogs=[WatchdogSpec(name="cf-5m", cron_minutes=parse_cron_minutes("4-59/5 * * * *"))],
            extra_workflow_triggers=extra_triggers,
        )

        # 1. At most 1 active writer in the upptime concurrency group and 1 in status-data-master at all times.
        self.assertEqual(summary["max_concurrent_upptime_writers"], 1)
        self.assertEqual(summary["max_concurrent_snapshot_writers"], 1)
        self.assertEqual(summary["corrupted_writes"], 0)

        # 2. Verify all completed history/graph writes have strictly non-overlapping [started_at, completed_at) intervals!
        all_writes = sorted(
            sim.history_write_log + sim.graph_write_log,
            key=lambda w: w["started_at"],
        )
        self.assertGreater(len(all_writes), 280)
        for prev, curr in zip(all_writes, all_writes[1:]):
            self.assertLessEqual(
                prev["completed_at"],
                curr["started_at"],
                f"Overlapping master git write detected: {prev} vs {curr}",
            )

        # 3. Decoupled site.yml ran CONCURRENTLY with Uptime CI without delaying Uptime CI!
        self.assertTrue(sim.concurrent_site_and_uptime_overlap_seen)

        # 4. The hung 03:02Z run was killed cleanly at timeout-minutes (10 min), NOT 360 min!
        timed_out_runs = [r for r in sim.runs if r.workflow == "uptime.yml" and r.conclusion == "timed_out"]
        self.assertEqual(len(timed_out_runs), 1)
        hung = timed_out_runs[0]
        assert hung.run_started_at is not None and hung.completed_at is not None
        self.assertEqual(hung.completed_at - hung.run_started_at, dt.timedelta(minutes=10))
        # Because the lock released at 10m, overall 24h max gap stayed <= 20m (zero 6-hour lockup!).
        self.assertLessEqual(summary["max_inter_run_gap_minutes"], 20.0)
        self.assertEqual(summary["gaps_exceeding_20m_sla"], 0)

    def test_flock_statestore_blocks_concurrent_threads_and_stays_idempotent_over_288_slots(self):
        """Real OS fcntl.flock on uptime_dispatch.StateStore allows strictly 1 writer per slot across 288 slots."""
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "dispatch-state"
            base = NOV18_DAY_START
            with uptime_dispatch.StateStore(state_dir) as store:
                store.initialize(base - dt.timedelta(minutes=5))

            class _AcceptOpener:
                def __init__(self):
                    self.count = 0
                    self._lock = threading.Lock()

                def open(self, request, timeout=None):
                    with self._lock:
                        self.count += 1
                    return _FakeHTTPResponse(204, b"")

            opener = _AcceptOpener()

            # Part A: Hammer the SAME 5-minute slot from 8 concurrent threads simultaneously.
            slot_time = base + dt.timedelta(minutes=2)
            barrier = threading.Barrier(8)

            def attempt_tick(at: dt.datetime) -> str:
                barrier.wait(timeout=5)
                try:
                    with uptime_dispatch.StateStore(state_dir) as s:
                        state = s.load()
                        s.allow_tick(state, at)
                        reserved = s.precommit(state, at)
                        failure, accepted = uptime_dispatch.dispatch("placeholder_offline_token", opener=opener)
                        if accepted:
                            s.settle(reserved, "accepted", accepted=True)
                            return "accepted"
                        s.settle(reserved, "held", failure_class=failure)
                        return "held"
                except uptime_dispatch.TimerError:
                    return "rejected"

            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                outcomes = list(pool.map(lambda _: attempt_tick(slot_time), range(8)))

            self.assertEqual(outcomes.count("accepted"), 1)
            self.assertEqual(outcomes.count("rejected"), 7)
            self.assertEqual(opener.count, 1)

            # Part B: Drive the remaining 287 slots (full 24h = 288 slots), including an injected
            # transient 503 circuit-hold at slot 100 -> custodian rearm at slot 101 -> resume at slot 102!
            class _Fail503Opener:
                def open(self, request, timeout=None):
                    raise urllib.error.HTTPError(request.full_url, 503, "Unavailable", {}, None)

            accepted_slots = 1
            for slot in range(1, 288):
                at = base + dt.timedelta(minutes=slot * 5 + 2)
                if slot == 100:
                    # Simulate ambiguous 503 -> holds circuit durably without inventing acceptance.
                    with uptime_dispatch.StateStore(state_dir) as s:
                        state = s.load()
                        s.allow_tick(state, at)
                        reserved = s.precommit(state, at)
                        failure, accepted = uptime_dispatch.dispatch(
                            "placeholder_offline_token", opener=_Fail503Opener()
                        )
                        self.assertFalse(accepted)
                        self.assertEqual(failure, "ambiguous_response")
                        s.settle(reserved, "held", failure_class=failure)
                    # Attempting an overlapping tick while held MUST fail closed.
                    with self.assertRaises(uptime_dispatch.TimerError):
                        with uptime_dispatch.StateStore(state_dir) as s:
                            s.allow_tick(s.load(), at + dt.timedelta(minutes=5))
                elif slot == 101:
                    # Custodian rearm (no POST sent).
                    with uptime_dispatch.StateStore(state_dir) as s:
                        rearmed = s.rearm(at)
                        self.assertEqual(rearmed["phase"], "rearmed")
                        self.assertEqual(rearmed["circuit"], uptime_dispatch.CIRCUIT_CLOSED)
                else:
                    # Also try a duplicate within the same slot immediately after acceptance.
                    with uptime_dispatch.StateStore(state_dir) as s:
                        state = s.load()
                        s.allow_tick(state, at)
                        reserved = s.precommit(state, at)
                        failure, accepted = uptime_dispatch.dispatch("placeholder_offline_token", opener=opener)
                        self.assertIsNone(failure)
                        self.assertTrue(accepted)
                        s.settle(reserved, "accepted", accepted=True)
                        accepted_slots += 1
                    with self.assertRaises(uptime_dispatch.TimerError):
                        with uptime_dispatch.StateStore(state_dir) as s:
                            s.allow_tick(s.load(), at + dt.timedelta(seconds=30))

            final_state = json.loads((state_dir / uptime_dispatch.STATE_NAME).read_text(encoding="utf-8"))
            self.assertEqual(final_state["phase"], "accepted")
            self.assertEqual(final_state["circuit"], uptime_dispatch.CIRCUIT_CLOSED)
            self.assertEqual(final_state["generation"], 287)  # 286 accepted + 1 held at slot 100
            self.assertEqual(accepted_slots, 286)
            self.assertEqual(opener.count, 286)
            self.assertEqual(stat.S_IMODE((state_dir / uptime_dispatch.STATE_NAME).stat().st_mode), 0o600)
            # Re-validate cross-field schema invariants via StateStore.load().
            with uptime_dispatch.StateStore(state_dir) as s:
                self.assertEqual(s.load()["generation"], 287)

    def test_status_data_snapshot_idempotency_and_non_corrupting_history_graphs_over_transitions(self):
        """Real git repo test: repeated & parallel status_data.py snapshots are byte-identical and preserve history/graphs."""
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            for name in (".upptimerc.yml", "catalog.yml", "COVERAGE.md"):
                shutil.copy(ROOT / name, repo / name)
            for name in ("history", "contracts"):
                shutil.copytree(ROOT / name, repo / name)
            # Copy representative graphs directory assets to assert zero corruption across commits.
            sample_graph_dir = repo / "graphs/9-router-api-health"
            shutil.copytree(ROOT / "graphs/9-router-api-health", sample_graph_dir)
            original_graph_hashes = {
                p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(sample_graph_dir.iterdir())
                if p.is_file()
            }
            self.assertTrue(original_graph_hashes)

            def run_git(*args: str) -> str:
                return subprocess.check_output(args, cwd=repo, text=True).strip()

            run_git("git", "init", "-q")
            run_git("git", "config", "user.name", "Simulation Test")
            run_git("git", "config", "user.email", "test@example.invalid")
            run_git("git", "add", ".")
            run_git("git", "commit", "-qm", "Baseline monitoring state")

            script = str(ROOT / "scripts/status_data.py")

            # Simulate serialized Upptime history updates (down -> up recovery) plus repeated snapshot builds.
            target_history = repo / "history/9-router-api-health.yml"
            transitions = [
                ("down", 530, 82, "2026-11-18T01:57:25Z", "🟥 9Router API Health is down (530 in 82 ms) [skip ci] [upptime]"),
                ("up", 200, 315, "2026-11-18T07:48:13Z", "🟩 9Router API Health is up (200 in 315 ms) [skip ci] [upptime]"),
                ("up", 200, 290, "2026-11-18T08:05:13Z", "🟩 9Router API Health is up (200 in 290 ms) [skip ci] [upptime]"),
            ]

            previous_evidence: str | None = None
            for idx, (status_val, code, resp_ms, ts_iso, commit_msg) in enumerate(transitions, start=1):
                record = yaml.safe_load(target_history.read_text(encoding="utf-8"))
                record["status"] = status_val
                record["code"] = code
                record["responseTime"] = resp_ms
                record["lastUpdated"] = ts_iso
                # Atomic write mimicking serialized writer discipline.
                tmp_hist = target_history.with_suffix(".yml.tmp")
                tmp_hist.write_text(yaml.safe_dump(record, sort_keys=False), encoding="utf-8")
                os.replace(tmp_hist, target_history)

                run_git("git", "add", "history/9-router-api-health.yml")
                run_git("git", "commit", "-q", f"--date={ts_iso}", "-m", commit_msg)
                sha = run_git("git", "rev-parse", "HEAD")

                receipt_path = repo / f"receipt-{idx}.json"
                receipt_path.write_text(
                    json.dumps({"head_sha": sha, "id": 5000 + idx, "run_started_at": ts_iso}),
                    encoding="utf-8",
                )

                # Execute 4 overlapping/concurrent snapshot builds for the SAME receipt into isolated outputs.
                def build_snapshot_copy(worker_id: int) -> tuple[bytes, bytes]:
                    v1_out = repo / f"out-{idx}-{worker_id}-v1.json"
                    v2_out = repo / f"out-{idx}-{worker_id}-v2.json"
                    subprocess.check_call(
                        [
                            sys.executable,
                            script,
                            "snapshot",
                            "--run",
                            str(receipt_path),
                            "--output",
                            str(v1_out),
                            "--output-v2",
                            str(v2_out),
                        ],
                        cwd=repo,
                        stdout=subprocess.DEVNULL,
                    )
                    return v1_out.read_bytes(), v2_out.read_bytes()

                with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                    built = list(pool.map(build_snapshot_copy, range(4)))

                # Byte-for-byte idempotency across all 4 concurrent builds!
                v1_ref, v2_ref = built[0]
                for v1_bytes, v2_bytes in built[1:]:
                    self.assertEqual(v1_bytes, v1_ref)
                    self.assertEqual(v2_bytes, v2_ref)

                # Verify valid schema, exact outage vs operational classification, and monotonic evidence!
                v2_doc = json.loads(v2_ref.decode("utf-8"))
                self.assertEqual(len(v2_doc["checks"]), len(ACTIVE_CHECKS))
                self.assertEqual(len({c["slug"] for c in v2_doc["checks"]}), len(ACTIVE_CHECKS))
                router_row = next(c for c in v2_doc["checks"] if c["slug"] == "9-router-api-health")
                self.assertEqual(router_row["status"], status_val)
                self.assertEqual(router_row["lastEvidenceAt"], ts_iso)
                if previous_evidence is not None:
                    self.assertGreater(router_row["lastEvidenceAt"], previous_evidence)
                previous_evidence = router_row["lastEvidenceAt"]

                # Evaluate with freshness_watchdog right after the commit (+2 min) and after a 25-min gap!
                at_fresh = watchdog.parse_utc_timestamp(ts_iso) + dt.timedelta(minutes=2)
                at_stale = watchdog.parse_utc_timestamp(ts_iso) + dt.timedelta(minutes=25)
                assert at_fresh is not None and at_stale is not None

                cls_fresh = watchdog.classify_snapshot_incidents(v2_doc, at_fresh)
                cls_stale = watchdog.classify_snapshot_incidents(v2_doc, at_stale)
                if status_val == "down":
                    self.assertEqual(cls_fresh.incident_class, "service_outage")
                    self.assertIn("9-router-api-health", cls_fresh.confirmed_service_outages)
                    self.assertEqual(cls_stale.confirmed_service_outages, [])
                    self.assertIn("9-router-api-health", cls_stale.stale_outage_observations)
                else:
                    self.assertNotIn("9-router-api-health", cls_fresh.confirmed_service_outages)
                    self.assertEqual(cls_stale.confirmed_service_outages, [])
                    self.assertIn("9-router-api-health", cls_stale.missed_observations)

            # Assert ALL history YAML files remain valid and graph files remained untouched/uncorrupted.
            for hist_file in sorted((repo / "history").glob("*.yml")):
                parsed = yaml.safe_load(hist_file.read_text(encoding="utf-8"))
                self.assertIsInstance(parsed, dict)
                self.assertIn("url", parsed)
                self.assertIn("status", parsed)
            after_graph_hashes = {
                p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(sample_graph_dir.iterdir())
                if p.is_file()
            }
            self.assertEqual(after_graph_hashes, original_graph_hashes)


# ---------------------------------------------------------------------------
# Test Suite 5: End-to-End Watchdog CLI Replay & Public-Diff Hygiene
# ---------------------------------------------------------------------------

class WatchdogCLIEndToEndReplayTest(unittest.TestCase):
    """Exercise scripts/freshness_watchdog.py main() CLI across Nov 18 failure checkpoints."""

    def test_cli_end_to_end_nov18_checkpoints_and_return_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            runs_file = tmp_path / "nov18-runs.json"
            snap_file = tmp_path / "nov18-status-v2.json"
            report_file = tmp_path / "report.json"
            summary_file = tmp_path / "summary.md"

            # Checkpoint 1: 17 minutes after 09:51:17Z -> approaching_sla, triggers heal strictly <= 20m, rc=0.
            runs_file.write_text(
                json.dumps(
                    {
                        "workflow_runs": [
                            {
                                "id": 44279809841,
                                "event": "schedule",
                                "status": "completed",
                                "conclusion": "success",
                                "head_branch": "master",
                                "head_sha": "a" * 40,
                                "created_at": "2026-11-18T09:51:17Z",
                                "run_started_at": "2026-11-18T09:51:17Z",
                                "updated_at": "2026-11-18T09:52:00Z",
                            },
                            {
                                "id": 44261726165,
                                "event": "schedule",
                                "status": "completed",
                                "conclusion": "success",
                                "head_branch": "master",
                                "head_sha": "a" * 40,
                                "created_at": "2026-11-18T07:48:13Z",
                                "run_started_at": "2026-11-18T07:48:13Z",
                                "updated_at": "2026-11-18T07:49:50Z",
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )
            snap_file.write_text(
                json.dumps(
                    {
                        "schemaVersion": 2,
                        "sourceSha": "a" * 40,
                        "monitor": {"runId": 44279809841, "sourceSha": "a" * 40, "startedAt": "2026-11-18T09:51:17Z"},
                        "checks": [
                            {
                                "slug": c["slug"],
                                "name": c["name"],
                                "group": c["group"],
                                "status": "up",
                                "lastEvidenceAt": "2026-11-18T09:51:17Z",
                            }
                            for c in ACTIVE_CHECKS
                        ],
                    }
                ),
                encoding="utf-8",
            )

            dispatches: list[tuple[str, str]] = []

            class _RecordingOpener:
                def open(self, request, timeout=None):
                    dispatches.append((request.get_method(), request.full_url))
                    return _FakeHTTPResponse(204, b"")

            saved_token = os.environ.get("GITHUB_TOKEN")
            os.environ["GITHUB_TOKEN"] = "placeholder_offline_token"
            try:
                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    rc = watchdog.main(
                        [
                            "--runs-file", str(runs_file),
                            "--snapshot-file", str(snap_file),
                            "--now", "2026-11-18T10:08:17Z",  # exact +17m00s
                            "--heal",
                            "--fail-on-stale",
                            "--json-output", str(report_file),
                            "--summary-file", str(summary_file),
                        ],
                        client_factory=lambda repo, tok: watchdog.GitHubActionsClient(
                            repo, token=tok, opener=_RecordingOpener()
                        ),
                    )
            finally:
                if saved_token is None:
                    os.environ.pop("GITHUB_TOKEN", None)
                else:
                    os.environ["GITHUB_TOKEN"] = saved_token

            self.assertEqual(rc, 0)
            self.assertEqual(len(dispatches), 1)
            report = json.loads(report_file.read_text(encoding="utf-8"))
            self.assertEqual(report["run_analysis"]["freshness"]["state"], "approaching_sla")
            self.assertEqual(report["run_analysis"]["freshness"]["age_minutes"], 17.0)
            self.assertFalse(report["run_analysis"]["freshness"]["sla_breached"])
            self.assertEqual(report["heal_action"]["action"], "dispatched")
            self.assertEqual(report["snapshot_classification"]["incident_class"], "operational")

            # Checkpoint 2: 5 hours later without heal -> stale_monitoring + missed_observation + rc=1 on --fail-on-stale.
            stdout2 = io.StringIO()
            with contextlib.redirect_stdout(stdout2):
                rc_stale = watchdog.main(
                    [
                        "--runs-file", str(runs_file),
                        "--snapshot-file", str(snap_file),
                        "--now", "2026-11-18T14:51:17Z",  # +300m (5h into the 8.6h Nov 18 gap)
                        "--heal",
                        "--dry-run",
                        "--fail-on-stale",
                    ]
                )
            self.assertEqual(rc_stale, 1)
            stale_report = json.loads(stdout2.getvalue())
            self.assertEqual(stale_report["run_analysis"]["freshness"]["state"], "stale_monitoring")
            self.assertEqual(stale_report["run_analysis"]["scheduler_diagnosis"], "cron_schedule_gap")
            self.assertEqual(stale_report["snapshot_classification"]["incident_class"], "missed_observation")
            self.assertEqual(stale_report["snapshot_classification"]["confirmed_service_outages"], [])
            self.assertEqual(stale_report["snapshot_classification"]["healthy_checks"], [])
            self.assertEqual(
                len(stale_report["snapshot_classification"]["missed_observations"]),
                len(ACTIVE_CHECKS),
            )
            self.assertEqual(stale_report["heal_action"]["action"], "dry_run_would_dispatch")


if __name__ == "__main__":
    unittest.main()
