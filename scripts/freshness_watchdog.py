#!/usr/bin/env python3
"""Zero-secret freshness watchdog and self-healing trigger for service-status (#84).

Evaluates automatic Uptime CI observation freshness against the 20-minute SLA,
separates scheduler/monitoring gaps (missed observations) from confirmed
service outages (#60-#63), and optionally dispatches a bounded self-healing
workflow_dispatch or repository_dispatch trigger when monitoring is stale and
no run is already active or inside the dispatch cooldown window.

Uses Python standard library only. Never logs credentials or raw API bodies.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import datetime as dt
import http.client
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_REPO = "Kitkitkittt/service-status"
DEFAULT_BRANCH = "master"
DEFAULT_WORKFLOW = "uptime.yml"
DEFAULT_SNAPSHOT_WORKFLOW = "status-data.yml"
DEFAULT_EVENT_TYPE = "uptime"
DEFAULT_SLOT_MINUTES = 5
DEFAULT_SLA_MINUTES = 20
DEFAULT_HEAL_AFTER_MINUTES = 15
DEFAULT_COOLDOWN_MINUTES = 5
DEFAULT_SNAPSHOT_GRACE_MINUTES = 5
DEFAULT_FUTURE_SKEW_SECONDS = 60
DEFAULT_TIMEOUT_SECONDS = 15
DEFAULT_GET_RETRIES = 3
DEFAULT_BACKOFF_SECONDS = 1.0
MAX_TOKEN_BYTES = 4096

REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
WORKFLOW_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+\.ya?ml$")
BRANCH_PATTERN = re.compile(r"^[A-Za-z0-9._/-]{1,128}$")
EVENT_TYPE_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

ACTIVE_RUN_STATUSES = frozenset({"queued", "in_progress", "waiting", "pending", "requested"})
FAILURE_CONCLUSIONS = frozenset({"failure", "timed_out", "cancelled", "startup_failure", "action_required"})
DISPATCH_EVENTS = frozenset({"workflow_dispatch", "repository_dispatch"})


class WatchdogError(Exception):
    """Bounded, non-secret error raised by the freshness watchdog."""


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so bearer credentials are never replayed."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise WatchdogError("HTTP redirect refused")


@dataclass(frozen=True)
class FreshnessAssessment:
    """Result of evaluating a single observation timestamp against the SLA."""

    state: str  # fresh | approaching_sla | stale_monitoring | monitoring_unknown
    reason: str
    evidence_at: str | None
    evaluated_at: str
    age_seconds: int | None
    age_minutes: float | None
    sla_minutes: int
    heal_after_minutes: int
    slot_minutes: int
    sla_breached: bool
    needs_heal: bool
    missed_slots: int | None


@dataclass(frozen=True)
class RunSummary:
    """Minimal non-secret summary of a GitHub Actions workflow run."""

    id: int
    event: str
    status: str
    conclusion: str | None
    head_branch: str | None
    head_sha: str | None
    created_at: str | None
    run_started_at: str | None
    updated_at: str | None


@dataclass(frozen=True)
class RunAnalysis:
    """Freshness and scheduler-gap diagnosis derived from workflow runs."""

    workflow: str
    branch: str
    freshness: FreshnessAssessment
    scheduler_diagnosis: str
    latest_success: RunSummary | None
    latest_failure: RunSummary | None
    active_run_ids: list[int]
    recent_dispatch_ids: list[int]
    completed_success_count: int
    max_observed_gap_minutes: float | None
    gaps_exceeding_sla: int
    should_dispatch: bool
    skip_reason: str | None


@dataclass(frozen=True)
class CheckClassification:
    """Per-check separation of service health vs monitoring freshness."""

    slug: str
    name: str
    group: str
    status: str
    freshness: str  # fresh | stale | unknown
    kind: str  # operational | service_outage | service_degraded | stale_outage | stale_degraded | missed_observation | monitoring_pending
    last_evidence_at: str | None
    age_minutes: int | None
    missed_slots: int | None


@dataclass(frozen=True)
class SnapshotClassification:
    """Snapshot-level separation of confirmed outages vs missed observations."""

    incident_class: str  # operational | service_outage | service_degraded | missed_observation | monitoring_unknown
    schema_version: int | None
    source_sha: str | None
    total_checks: int
    monitoring_stale: bool
    monitor_freshness: FreshnessAssessment | None
    confirmed_service_outages: list[str]
    confirmed_service_degraded: list[str]
    stale_outage_observations: list[str]
    missed_observations: list[str]
    pending_observations: list[str]
    healthy_checks: list[str]
    checks: list[CheckClassification]


@dataclass(frozen=True)
class SnapshotLagAssessment:
    """Assessment of whether status-data snapshot publishing lags Uptime CI."""

    lagging: bool
    reason: str
    uptime_success_at: str | None
    snapshot_success_at: str | None
    active_snapshot_run_ids: list[int]
    recent_snapshot_dispatch_ids: list[int]
    should_dispatch: bool
    skip_reason: str | None


def format_utc(value: dt.datetime) -> str:
    """Format an aware datetime as ISO-8601 UTC with trailing Z."""
    return value.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def parse_utc_timestamp(value: object) -> dt.datetime | None:
    """Parse an ISO-8601 timezone-aware timestamp into UTC, or return None."""
    if isinstance(value, dt.datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            return None
        return value.astimezone(dt.timezone.utc)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(dt.timezone.utc)


def validate_identifiers(repo: str, workflow: str, branch: str, event_type: str = DEFAULT_EVENT_TYPE) -> None:
    """Fail closed on malformed repository, workflow, branch, or event identifiers."""
    if not REPO_PATTERN.fullmatch(repo):
        raise WatchdogError(f"invalid repository identifier: {repo!r}")
    if not WORKFLOW_PATTERN.fullmatch(workflow):
        raise WatchdogError(f"invalid workflow filename: {workflow!r}")
    if not BRANCH_PATTERN.fullmatch(branch) or ".." in branch:
        raise WatchdogError(f"invalid branch name: {branch!r}")
    if not EVENT_TYPE_PATTERN.fullmatch(event_type):
        raise WatchdogError(f"invalid repository_dispatch event_type: {event_type!r}")


def validate_window_parameters(
    *,
    sla_minutes: int,
    heal_after_minutes: int,
    slot_minutes: int,
    cooldown_minutes: int,
) -> None:
    """Ensure freshness window parameters are positive and internally consistent."""
    if slot_minutes <= 0:
        raise WatchdogError("slot_minutes must be positive")
    if sla_minutes < slot_minutes:
        raise WatchdogError("sla_minutes must be >= slot_minutes")
    if heal_after_minutes <= 0 or heal_after_minutes > sla_minutes:
        raise WatchdogError("heal_after_minutes must be in (0, sla_minutes]")
    if cooldown_minutes < 0:
        raise WatchdogError("cooldown_minutes must be >= 0")


def evaluate_freshness_window(
    latest_evidence_at: str | dt.datetime | None,
    now: dt.datetime,
    *,
    sla_minutes: int = DEFAULT_SLA_MINUTES,
    slot_minutes: int = DEFAULT_SLOT_MINUTES,
    heal_after_minutes: int = DEFAULT_HEAL_AFTER_MINUTES,
    future_skew_seconds: int = DEFAULT_FUTURE_SKEW_SECONDS,
) -> FreshnessAssessment:
    """Evaluate observation timestamp freshness against the 20-minute SLA."""
    validate_window_parameters(
        sla_minutes=sla_minutes,
        heal_after_minutes=heal_after_minutes,
        slot_minutes=slot_minutes,
        cooldown_minutes=0,
    )
    now_utc = parse_utc_timestamp(now)
    if now_utc is None:
        raise WatchdogError("evaluation time must be timezone-aware")
    evaluated_iso = format_utc(now_utc)

    if latest_evidence_at is None:
        return FreshnessAssessment(
            state="monitoring_unknown",
            reason="no_successful_observation",
            evidence_at=None,
            evaluated_at=evaluated_iso,
            age_seconds=None,
            age_minutes=None,
            sla_minutes=sla_minutes,
            heal_after_minutes=heal_after_minutes,
            slot_minutes=slot_minutes,
            sla_breached=True,
            needs_heal=True,
            missed_slots=None,
        )

    evidence_utc = parse_utc_timestamp(latest_evidence_at)
    if evidence_utc is None:
        return FreshnessAssessment(
            state="monitoring_unknown",
            reason="invalid_observation_timestamp",
            evidence_at=None,
            evaluated_at=evaluated_iso,
            age_seconds=None,
            age_minutes=None,
            sla_minutes=sla_minutes,
            heal_after_minutes=heal_after_minutes,
            slot_minutes=slot_minutes,
            sla_breached=True,
            needs_heal=False,
            missed_slots=None,
        )

    evidence_iso = format_utc(evidence_utc)
    raw_age_seconds = (now_utc - evidence_utc).total_seconds()
    if raw_age_seconds < -future_skew_seconds:
        return FreshnessAssessment(
            state="monitoring_unknown",
            reason="clock_skew_future_timestamp",
            evidence_at=evidence_iso,
            evaluated_at=evaluated_iso,
            age_seconds=int(raw_age_seconds),
            age_minutes=round(raw_age_seconds / 60.0, 2),
            sla_minutes=sla_minutes,
            heal_after_minutes=heal_after_minutes,
            slot_minutes=slot_minutes,
            sla_breached=True,
            needs_heal=False,
            missed_slots=None,
        )

    age_seconds = max(0, int(raw_age_seconds))
    age_minutes = round(age_seconds / 60.0, 2)
    slot_seconds = slot_minutes * 60
    sla_seconds = sla_minutes * 60
    heal_seconds = heal_after_minutes * 60

    # A 5-minute cadence expects a new observation every slot_seconds;
    # missed_slots counts full scheduled intervals elapsed without a new sample.
    missed_slots = max(0, (age_seconds // slot_seconds) - 1)

    if age_seconds > sla_seconds:
        return FreshnessAssessment(
            state="stale_monitoring",
            reason="freshness_sla_exceeded",
            evidence_at=evidence_iso,
            evaluated_at=evaluated_iso,
            age_seconds=age_seconds,
            age_minutes=age_minutes,
            sla_minutes=sla_minutes,
            heal_after_minutes=heal_after_minutes,
            slot_minutes=slot_minutes,
            sla_breached=True,
            needs_heal=True,
            missed_slots=missed_slots,
        )

    if age_seconds >= heal_seconds:
        return FreshnessAssessment(
            state="approaching_sla",
            reason="approaching_freshness_sla",
            evidence_at=evidence_iso,
            evaluated_at=evaluated_iso,
            age_seconds=age_seconds,
            age_minutes=age_minutes,
            sla_minutes=sla_minutes,
            heal_after_minutes=heal_after_minutes,
            slot_minutes=slot_minutes,
            sla_breached=False,
            needs_heal=True,
            missed_slots=missed_slots,
        )

    return FreshnessAssessment(
        state="fresh",
        reason="within_freshness_window",
        evidence_at=evidence_iso,
        evaluated_at=evaluated_iso,
        age_seconds=age_seconds,
        age_minutes=age_minutes,
        sla_minutes=sla_minutes,
        heal_after_minutes=heal_after_minutes,
        slot_minutes=slot_minutes,
        sla_breached=False,
        needs_heal=False,
        missed_slots=missed_slots,
    )


def _summarize_run(raw: dict) -> RunSummary | None:
    if not isinstance(raw, dict):
        return None
    run_id = raw.get("id")
    if not isinstance(run_id, int) or isinstance(run_id, bool) or run_id <= 0:
        return None
    return RunSummary(
        id=run_id,
        event=str(raw.get("event") or ""),
        status=str(raw.get("status") or ""),
        conclusion=str(raw["conclusion"]) if raw.get("conclusion") is not None else None,
        head_branch=str(raw["head_branch"]) if raw.get("head_branch") is not None else None,
        head_sha=str(raw["head_sha"]) if raw.get("head_sha") is not None else None,
        created_at=format_utc(parsed) if (parsed := parse_utc_timestamp(raw.get("created_at"))) else None,
        run_started_at=format_utc(parsed) if (parsed := parse_utc_timestamp(raw.get("run_started_at"))) else None,
        updated_at=format_utc(parsed) if (parsed := parse_utc_timestamp(raw.get("updated_at"))) else None,
    )


def _run_timestamp(run: RunSummary) -> dt.datetime | None:
    """Use run_started_at conservatively (matching status_data.py), falling back to created_at."""
    return parse_utc_timestamp(run.run_started_at) or parse_utc_timestamp(run.created_at)


def analyze_workflow_runs(
    runs: list[dict],
    now: dt.datetime,
    *,
    workflow: str = DEFAULT_WORKFLOW,
    branch: str = DEFAULT_BRANCH,
    sla_minutes: int = DEFAULT_SLA_MINUTES,
    slot_minutes: int = DEFAULT_SLOT_MINUTES,
    heal_after_minutes: int = DEFAULT_HEAL_AFTER_MINUTES,
    cooldown_minutes: int = DEFAULT_COOLDOWN_MINUTES,
    future_skew_seconds: int = DEFAULT_FUTURE_SKEW_SECONDS,
) -> RunAnalysis:
    """Diagnose freshness, cron gaps, active runs, and dispatch eligibility."""
    validate_window_parameters(
        sla_minutes=sla_minutes,
        heal_after_minutes=heal_after_minutes,
        slot_minutes=slot_minutes,
        cooldown_minutes=cooldown_minutes,
    )
    now_utc = parse_utc_timestamp(now)
    if now_utc is None:
        raise WatchdogError("evaluation time must be timezone-aware")

    summaries: list[RunSummary] = []
    for item in runs:
        summary = _summarize_run(item)
        if summary is None:
            continue
        if summary.head_branch is not None and summary.head_branch != branch:
            continue
        summaries.append(summary)

    # Sort descending by conservative start time, breaking ties by higher run id.
    epoch = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
    summaries.sort(key=lambda r: (_run_timestamp(r) or epoch, r.id), reverse=True)

    active_runs = [r for r in summaries if r.status in ACTIVE_RUN_STATUSES]
    success_runs = [r for r in summaries if r.status == "completed" and r.conclusion == "success"]
    latest_success = success_runs[0] if success_runs else None

    latest_success_ts = _run_timestamp(latest_success) if latest_success else None
    freshness = evaluate_freshness_window(
        latest_success_ts,
        now_utc,
        sla_minutes=sla_minutes,
        slot_minutes=slot_minutes,
        heal_after_minutes=heal_after_minutes,
        future_skew_seconds=future_skew_seconds,
    )

    # Detect whether a newer failed/timed-out run exists after the last success.
    latest_failure: RunSummary | None = None
    for run in summaries:
        if run.status == "completed" and run.conclusion in FAILURE_CONCLUSIONS:
            fail_ts = _run_timestamp(run)
            if latest_success_ts is None or (fail_ts is not None and fail_ts > latest_success_ts):
                latest_failure = run
                break

    # Detect recent manual/watchdog dispatches within cooldown_minutes.
    cooldown_delta = dt.timedelta(minutes=cooldown_minutes)
    recent_dispatches: list[RunSummary] = []
    for run in summaries:
        if run.event not in DISPATCH_EVENTS:
            continue
        created = parse_utc_timestamp(run.created_at) or _run_timestamp(run)
        if created is None:
            continue
        if dt.timedelta(seconds=-future_skew_seconds) <= (now_utc - created) < cooldown_delta:
            recent_dispatches.append(run)

    # Measure historical gaps between consecutive successful runs in this window.
    success_times = [ts for r in success_runs if (ts := _run_timestamp(r)) is not None]
    gap_minutes: list[float] = []
    for newer, older in zip(success_times, success_times[1:]):
        diff = (newer - older).total_seconds() / 60.0
        if diff >= 0:
            gap_minutes.append(round(diff, 2))
    max_observed_gap = max(gap_minutes) if gap_minutes else None
    gaps_exceeding_sla = sum(1 for gap in gap_minutes if gap > sla_minutes)

    # Separate scheduler/cron gap from active run or workflow execution failure.
    if not freshness.needs_heal and not freshness.sla_breached:
        diagnosis = "healthy"
    elif active_runs:
        diagnosis = "run_in_progress"
    elif latest_failure is not None:
        diagnosis = "workflow_execution_failure"
    elif latest_success is None:
        diagnosis = "no_runs_observed"
    elif freshness.reason == "clock_skew_future_timestamp":
        diagnosis = "clock_skew_error"
    else:
        diagnosis = "cron_schedule_gap"

    # Decide bounded self-healing dispatch eligibility.
    should_dispatch = False
    skip_reason: str | None = None
    if not freshness.needs_heal:
        skip_reason = (
            "clock_skew_future_timestamp"
            if freshness.reason == "clock_skew_future_timestamp"
            else "within_heal_threshold"
        )
    elif active_runs:
        skip_reason = "active_run_in_progress"
    elif recent_dispatches:
        skip_reason = "dispatch_cooldown_active"
    else:
        should_dispatch = True

    return RunAnalysis(
        workflow=workflow,
        branch=branch,
        freshness=freshness,
        scheduler_diagnosis=diagnosis,
        latest_success=latest_success,
        latest_failure=latest_failure,
        active_run_ids=[r.id for r in active_runs],
        recent_dispatch_ids=[r.id for r in recent_dispatches],
        completed_success_count=len(success_runs),
        max_observed_gap_minutes=max_observed_gap,
        gaps_exceeding_sla=gaps_exceeding_sla,
        should_dispatch=should_dispatch,
        skip_reason=skip_reason,
    )


def evaluate_snapshot_lag(
    uptime_analysis: RunAnalysis,
    snapshot_runs: list[dict],
    now: dt.datetime,
    *,
    branch: str = DEFAULT_BRANCH,
    grace_minutes: int = DEFAULT_SNAPSHOT_GRACE_MINUTES,
    cooldown_minutes: int = DEFAULT_COOLDOWN_MINUTES,
    future_skew_seconds: int = DEFAULT_FUTURE_SKEW_SECONDS,
) -> SnapshotLagAssessment:
    """Detect whether status-data.yml failed to publish after a newer Uptime CI run."""
    now_utc = parse_utc_timestamp(now)
    if now_utc is None:
        raise WatchdogError("evaluation time must be timezone-aware")

    uptime_run = uptime_analysis.latest_success
    uptime_ts = _run_timestamp(uptime_run) if uptime_run else None
    uptime_completed_ts = (
        parse_utc_timestamp(uptime_run.updated_at) if uptime_run and uptime_run.updated_at else uptime_ts
    )

    summaries: list[RunSummary] = []
    for item in snapshot_runs:
        summary = _summarize_run(item)
        if summary is None:
            continue
        if summary.head_branch is not None and summary.head_branch != branch:
            continue
        summaries.append(summary)

    epoch = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
    summaries.sort(key=lambda r: (_run_timestamp(r) or epoch, r.id), reverse=True)

    active = [r for r in summaries if r.status in ACTIVE_RUN_STATUSES]
    successes = [r for r in summaries if r.status == "completed" and r.conclusion == "success"]
    latest_snap = successes[0] if successes else None
    snap_ts = _run_timestamp(latest_snap) if latest_snap else None

    cooldown_delta = dt.timedelta(minutes=cooldown_minutes)
    recent_dispatches = [
        r
        for r in summaries
        if r.event in DISPATCH_EVENTS
        and (created := parse_utc_timestamp(r.created_at) or _run_timestamp(r)) is not None
        and dt.timedelta(seconds=-future_skew_seconds) <= (now_utc - created) < cooldown_delta
    ]

    if uptime_ts is None or uptime_completed_ts is None:
        return SnapshotLagAssessment(
            lagging=False,
            reason="no_uptime_success_to_publish",
            uptime_success_at=None,
            snapshot_success_at=format_utc(snap_ts) if snap_ts else None,
            active_snapshot_run_ids=[r.id for r in active],
            recent_snapshot_dispatch_ids=[r.id for r in recent_dispatches],
            should_dispatch=False,
            skip_reason="no_uptime_success_to_publish",
        )

    # Consider snapshot lagging if no snapshot succeeded after Uptime CI started,
    # and the Uptime CI run finished more than grace_minutes ago.
    grace = dt.timedelta(minutes=grace_minutes)
    lagging = (snap_ts is None or snap_ts < uptime_ts) and (now_utc - uptime_completed_ts >= grace)

    if not lagging:
        return SnapshotLagAssessment(
            lagging=False,
            reason="snapshot_up_to_date" if (snap_ts and snap_ts >= uptime_ts) else "within_publish_grace_window",
            uptime_success_at=format_utc(uptime_ts),
            snapshot_success_at=format_utc(snap_ts) if snap_ts else None,
            active_snapshot_run_ids=[r.id for r in active],
            recent_snapshot_dispatch_ids=[r.id for r in recent_dispatches],
            should_dispatch=False,
            skip_reason="snapshot_not_lagging",
        )

    if active:
        return SnapshotLagAssessment(
            lagging=True,
            reason="snapshot_publish_in_progress",
            uptime_success_at=format_utc(uptime_ts),
            snapshot_success_at=format_utc(snap_ts) if snap_ts else None,
            active_snapshot_run_ids=[r.id for r in active],
            recent_snapshot_dispatch_ids=[r.id for r in recent_dispatches],
            should_dispatch=False,
            skip_reason="active_snapshot_run_in_progress",
        )

    if recent_dispatches:
        return SnapshotLagAssessment(
            lagging=True,
            reason="snapshot_dispatch_cooldown",
            uptime_success_at=format_utc(uptime_ts),
            snapshot_success_at=format_utc(snap_ts) if snap_ts else None,
            active_snapshot_run_ids=[],
            recent_snapshot_dispatch_ids=[r.id for r in recent_dispatches],
            should_dispatch=False,
            skip_reason="dispatch_cooldown_active",
        )

    return SnapshotLagAssessment(
        lagging=True,
        reason="snapshot_lags_latest_uptime_run",
        uptime_success_at=format_utc(uptime_ts),
        snapshot_success_at=format_utc(snap_ts) if snap_ts else None,
        active_snapshot_run_ids=[],
        recent_snapshot_dispatch_ids=[],
        should_dispatch=True,
        skip_reason=None,
    )


def classify_snapshot_incidents(
    snapshot: dict,
    now: dt.datetime,
    *,
    sla_minutes: int = DEFAULT_SLA_MINUTES,
    slot_minutes: int = DEFAULT_SLOT_MINUTES,
    future_skew_seconds: int = DEFAULT_FUTURE_SKEW_SECONDS,
) -> SnapshotClassification:
    """Separate confirmed service outages from scheduler/monitoring missed slots."""
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("checks"), list):
        raise WatchdogError("snapshot must be a JSON object with a 'checks' list")

    now_utc = parse_utc_timestamp(now)
    if now_utc is None:
        raise WatchdogError("evaluation time must be timezone-aware")

    monitor = snapshot.get("monitor")
    monitor_freshness: FreshnessAssessment | None = None
    if isinstance(monitor, dict):
        monitor_freshness = evaluate_freshness_window(
            monitor.get("startedAt"),
            now_utc,
            sla_minutes=sla_minutes,
            slot_minutes=slot_minutes,
            heal_after_minutes=min(DEFAULT_HEAL_AFTER_MINUTES, sla_minutes),
            future_skew_seconds=future_skew_seconds,
        )

    confirmed_outages: list[str] = []
    confirmed_degraded: list[str] = []
    stale_outages: list[str] = []
    missed_observations: list[str] = []
    pending_observations: list[str] = []
    healthy_checks: list[str] = []
    classified: list[CheckClassification] = []

    for check in snapshot["checks"]:
        if not isinstance(check, dict):
            raise WatchdogError("snapshot check entry must be an object")
        slug = str(check.get("slug") or "")
        name = str(check.get("name") or slug)
        group = str(check.get("group") or "")
        status = str(check.get("status") or "unknown")
        raw_evidence = check.get("lastEvidenceAt")

        assessment = evaluate_freshness_window(
            raw_evidence,
            now_utc,
            sla_minutes=sla_minutes,
            slot_minutes=slot_minutes,
            heal_after_minutes=min(DEFAULT_HEAL_AFTER_MINUTES, sla_minutes),
            future_skew_seconds=future_skew_seconds,
        )

        if assessment.state == "monitoring_unknown":
            freshness = "unknown"
            kind = "monitoring_pending"
            pending_observations.append(slug)
        elif assessment.state == "stale_monitoring":
            freshness = "stale"
            if status == "down":
                kind = "stale_outage"
                stale_outages.append(slug)
            elif status == "degraded":
                kind = "stale_degraded"
                stale_outages.append(slug)
            else:
                kind = "missed_observation"
                missed_observations.append(slug)
        else:
            freshness = "fresh"
            if status == "down":
                kind = "service_outage"
                confirmed_outages.append(slug)
            elif status == "degraded":
                kind = "service_degraded"
                confirmed_degraded.append(slug)
            elif status == "up":
                kind = "operational"
                healthy_checks.append(slug)
            else:
                kind = "monitoring_pending"
                pending_observations.append(slug)

        age_min_int = int(assessment.age_seconds // 60) if (assessment.age_seconds is not None and assessment.age_seconds >= 0) else None
        classified.append(
            CheckClassification(
                slug=slug,
                name=name,
                group=group,
                status=status,
                freshness=freshness,
                kind=kind,
                last_evidence_at=assessment.evidence_at,
                age_minutes=age_min_int,
                missed_slots=assessment.missed_slots if freshness == "stale" else (0 if freshness == "fresh" else None),
            )
        )

    monitoring_stale = bool(
        missed_observations
        or stale_outages
        or (monitor_freshness is not None and monitor_freshness.sla_breached)
    )

    # Strict separation: only fresh down/degraded checks classify as service outage/degraded.
    # Stale checks without a confirmed fresh outage classify as missed_observation.
    if confirmed_outages:
        incident_class = "service_outage"
    elif confirmed_degraded:
        incident_class = "service_degraded"
    elif missed_observations or stale_outages:
        incident_class = "missed_observation"
    elif pending_observations and not healthy_checks:
        incident_class = "monitoring_unknown"
    elif not classified:
        incident_class = "monitoring_unknown"
    else:
        incident_class = "operational"

    return SnapshotClassification(
        incident_class=incident_class,
        schema_version=snapshot.get("schemaVersion") if isinstance(snapshot.get("schemaVersion"), int) else None,
        source_sha=snapshot.get("sourceSha") if isinstance(snapshot.get("sourceSha"), str) else None,
        total_checks=len(classified),
        monitoring_stale=monitoring_stale,
        monitor_freshness=monitor_freshness,
        confirmed_service_outages=confirmed_outages,
        confirmed_service_degraded=confirmed_degraded,
        stale_outage_observations=stale_outages,
        missed_observations=missed_observations,
        pending_observations=pending_observations,
        healthy_checks=healthy_checks,
        checks=classified,
    )


def read_token_from_file(path: Path) -> str:
    """Read a GitHub token from a private file without exposing its value on error."""
    try:
        st = path.stat()
        if not path.is_file() or st.st_size <= 0 or st.st_size > MAX_TOKEN_BYTES:
            raise WatchdogError("token file size or type rejected")
        mode = stat.S_IMODE(st.st_mode)
        if mode & 0o037:
            raise WatchdogError("token file must not be group-writable or world-accessible")
        raw = path.read_bytes()
    except OSError as error:
        raise WatchdogError("token file unavailable") from error
    try:
        token = raw.decode("ascii").strip()
    except UnicodeDecodeError as error:
        raise WatchdogError("token file is not valid ASCII") from error
    if not token or any(ch.isspace() for ch in token):
        raise WatchdogError("token format invalid")
    return token


def resolve_token(*, token_env: str = "GITHUB_TOKEN", token_file: Path | None = None, required: bool = False) -> str | None:
    """Resolve an optional or required bearer token from file or environment variable."""
    if token_file is not None:
        return read_token_from_file(token_file)
    value = os.environ.get(token_env, "").strip()
    if value:
        if len(value.encode("utf-8")) > MAX_TOKEN_BYTES or any(ch.isspace() for ch in value):
            raise WatchdogError(f"environment token {token_env} has invalid format")
        return value
    if required:
        raise WatchdogError(f"no token available (set {token_env} or pass --token-file)")
    return None


def make_opener() -> urllib.request.OpenerDirector:
    """Direct HTTPS opener with empty proxy map and strict redirect refusal."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirectHandler)


class GitHubActionsClient:
    """Bounded, non-secret GitHub REST client for freshness checks and dispatches."""

    def __init__(
        self,
        repo: str,
        token: str | None = None,
        *,
        api_base: str = "https://api.github.com",
        timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
        get_retries: int = DEFAULT_GET_RETRIES,
        backoff_seconds: float = DEFAULT_BACKOFF_SECONDS,
        opener: urllib.request.OpenerDirector | None = None,
        sleeper=time.sleep,
    ):
        if not REPO_PATTERN.fullmatch(repo):
            raise WatchdogError(f"invalid repository identifier: {repo!r}")
        self.repo = repo
        self.token = token
        self.api_base = api_base.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.get_retries = max(1, get_retries)
        self.backoff_seconds = max(0.0, backoff_seconds)
        self.opener = opener or make_opener()
        self.sleeper = sleeper

    def _headers(self, *, with_json_body: bool = False) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "service-status-freshness-watchdog/1",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if with_json_body:
            headers["Content-Type"] = "application/json"
        return headers

    def get_json(self, path: str, query: dict[str, str | int] | None = None) -> dict:
        """Idempotent GET with bounded retries on transient 5xx/429/network errors."""
        qs = f"?{urllib.parse.urlencode(query)}" if query else ""
        url = f"{self.api_base}{path}{qs}"
        last_error: str = "unknown network error"

        for attempt in range(1, self.get_retries + 1):
            request = urllib.request.Request(url, headers=self._headers(), method="GET")
            try:
                with self.opener.open(request, timeout=self.timeout_seconds) as response:
                    status = response.status
                    body = response.read()
                if status != 200:
                    raise WatchdogError(f"unexpected HTTP {status} from GitHub API GET")
                return json.loads(body.decode("utf-8"))
            except urllib.error.HTTPError as error:
                code = error.code
                error.close()
                # Never leak raw error response bodies or credentials.
                if code in (401, 403, 404, 422):
                    raise WatchdogError(f"GitHub API GET rejected with HTTP {code}") from None
                last_error = f"HTTP {code}"
                retryable = code == 429 or 500 <= code < 600
            except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError):
                last_error = "transient transport failure"
                retryable = True
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise WatchdogError("GitHub API GET returned invalid JSON") from None

            if not retryable or attempt >= self.get_retries:
                raise WatchdogError(f"GitHub API GET failed after {attempt} attempt(s): {last_error}") from None
            self.sleeper(self.backoff_seconds * (2 ** (attempt - 1)))

        raise WatchdogError(f"GitHub API GET failed: {last_error}")

    def list_workflow_runs(self, workflow: str, branch: str, *, per_page: int = 20) -> list[dict]:
        """Fetch recent workflow runs for the pinned workflow and branch."""
        validate_identifiers(self.repo, workflow, branch)
        payload = self.get_json(
            f"/repos/{self.repo}/actions/workflows/{workflow}/runs",
            query={"branch": branch, "per_page": per_page},
        )
        runs = payload.get("workflow_runs")
        if not isinstance(runs, list):
            raise WatchdogError("GitHub API workflow_runs payload malformed")
        return runs

    def _post_once(self, path: str, payload: dict) -> tuple[bool, str]:
        """Send at most ONE POST (never retried to avoid duplicate triggers)."""
        if not self.token:
            raise WatchdogError("dispatch requires a GitHub token")
        url = f"{self.api_base}{path}"
        body = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=body,
            headers=self._headers(with_json_body=True),
            method="POST",
        )
        try:
            with self.opener.open(request, timeout=self.timeout_seconds) as response:
                status = response.status
                response.close()
        except urllib.error.HTTPError as error:
            code = error.code
            error.close()
            if code in (401, 403, 429):
                return False, f"definite_credential_or_rate_failure (HTTP {code})"
            if 400 <= code < 500:
                return False, f"definite_rejection (HTTP {code})"
            return False, f"ambiguous_response (HTTP {code})"
        except (WatchdogError, urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError):
            return False, "ambiguous_response (transport_or_redirect)"
        if status == 204:
            return True, "accepted (HTTP 204)"
        return False, f"ambiguous_response (HTTP {status})"

    def dispatch_workflow(self, workflow: str, ref: str) -> tuple[bool, str]:
        """Trigger a single workflow_dispatch run on the target branch."""
        validate_identifiers(self.repo, workflow, ref)
        return self._post_once(
            f"/repos/{self.repo}/actions/workflows/{workflow}/dispatches",
            {"ref": ref},
        )

    def dispatch_repository_event(self, event_type: str = DEFAULT_EVENT_TYPE) -> tuple[bool, str]:
        """Trigger a single repository_dispatch event (compatible with Upptime)."""
        validate_identifiers(self.repo, DEFAULT_WORKFLOW, DEFAULT_BRANCH, event_type)
        return self._post_once(
            f"/repos/{self.repo}/dispatches",
            {"event_type": event_type},
        )


def format_markdown_summary(report: dict) -> str:
    """Render a concise Markdown summary suitable for GITHUB_STEP_SUMMARY."""
    lines = ["## Uptime Freshness Watchdog Report", ""]
    lines.append(f"- **Evaluated at:** `{report['evaluated_at']}`")
    lines.append(f"- **Repository / Branch:** `{report['repo']}` (`{report['branch']}`)")

    run_analysis = report.get("run_analysis")
    if run_analysis:
        fresh = run_analysis["freshness"]
        age_display = f"{fresh['age_minutes']} min" if fresh["age_minutes"] is not None else "unknown"
        missed_display = str(fresh["missed_slots"]) if fresh["missed_slots"] is not None else "unknown"
        lines.extend(
            [
                f"- **Freshness state:** `{fresh['state']}` (SLA `<= {fresh['sla_minutes']} min`, heal `>= {fresh['heal_after_minutes']} min`)",
                f"- **Latest successful Uptime CI age:** `{age_display}` (estimated missed {fresh['slot_minutes']}-min slots: `{missed_display}`)",
                f"- **Scheduler diagnosis:** `{run_analysis['scheduler_diagnosis']}`",
            ]
        )
        if run_analysis["latest_success"]:
            latest = run_analysis["latest_success"]
            lines.append(
                f"- **Latest successful run:** `#{latest['id']}` (`{latest['event']}` started `{latest['run_started_at']}`)"
            )
        if run_analysis["latest_failure"]:
            fail = run_analysis["latest_failure"]
            lines.append(
                f"- **Newer failed run:** `#{fail['id']}` (`{fail['conclusion']}` started `{fail['run_started_at']}`)"
            )
        if run_analysis["active_run_ids"]:
            lines.append(f"- **Active Uptime CI runs:** `{run_analysis['active_run_ids']}`")
        if run_analysis["max_observed_gap_minutes"] is not None:
            lines.append(
                f"- **Observed inter-run max gap:** `{run_analysis['max_observed_gap_minutes']} min` "
                f"(`{run_analysis['gaps_exceeding_sla']}` gap(s) > {fresh['sla_minutes']} min)"
            )

    snap_lag = report.get("snapshot_lag")
    if snap_lag:
        lines.append(
            f"- **Snapshot publish lag:** `{snap_lag['lagging']}` (`{snap_lag['reason']}`)"
        )

    classification = report.get("snapshot_classification")
    if classification:
        lines.extend(
            [
                "",
                "### Outage vs Missed-Observation Separation",
                "",
                f"- **Incident class:** `{classification['incident_class']}`",
                f"- **Monitoring stale:** `{classification['monitoring_stale']}`",
                f"- **Confirmed fresh service outages:** `{len(classification['confirmed_service_outages'])}`"
                + (f" ({', '.join(classification['confirmed_service_outages'])})" if classification["confirmed_service_outages"] else ""),
                f"- **Confirmed fresh degraded checks:** `{len(classification['confirmed_service_degraded'])}`",
                f"- **Stale last-known outages (unverified):** `{len(classification['stale_outage_observations'])}`",
                f"- **Missed observations (scheduler gap, NOT service outage):** `{len(classification['missed_observations'])}`",
                f"- **Healthy fresh checks:** `{len(classification['healthy_checks'])}` / `{classification['total_checks']}`",
            ]
        )

    heal = report.get("heal_action")
    if heal:
        lines.extend(["", "### Self-Healing Action", ""])
        lines.append(f"- **Uptime trigger:** `{heal['action']}` ({heal['detail']})")
        if heal.get("snapshot_action"):
            lines.append(f"- **Snapshot trigger:** `{heal['snapshot_action']}` ({heal['snapshot_detail']})")

    return "\n".join(lines).strip() + "\n"


def load_runs_file(path: Path) -> list[dict]:
    """Load workflow runs from either a raw JSON list or a GitHub API envelope."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise WatchdogError(f"cannot read runs file: {path}") from error
    if isinstance(data, dict) and isinstance(data.get("workflow_runs"), list):
        return data["workflow_runs"]
    if isinstance(data, list):
        return data
    raise WatchdogError("runs file must be a JSON array or contain 'workflow_runs'")


def load_snapshot_file(path: Path) -> dict:
    """Load a published status.json or status-v2.json snapshot file."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise WatchdogError(f"cannot read snapshot file: {path}") from error
    if not isinstance(data, dict) or not isinstance(data.get("checks"), list):
        raise WatchdogError("snapshot file must be a JSON object with a 'checks' list")
    return data


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=DEFAULT_REPO, help="GitHub owner/repo (default: %(default)s)")
    parser.add_argument("--branch", default=DEFAULT_BRANCH, help="Target branch (default: %(default)s)")
    parser.add_argument("--workflow", default=DEFAULT_WORKFLOW, help="Uptime workflow filename (default: %(default)s)")
    parser.add_argument(
        "--snapshot-workflow",
        default=DEFAULT_SNAPSHOT_WORKFLOW,
        help="Snapshot publisher workflow filename (default: %(default)s)",
    )
    parser.add_argument("--event-type", default=DEFAULT_EVENT_TYPE, help="repository_dispatch event_type (default: %(default)s)")
    parser.add_argument("--sla-minutes", type=int, default=DEFAULT_SLA_MINUTES, help="Freshness SLA window in minutes (default: %(default)s)")
    parser.add_argument("--heal-after-minutes", type=int, default=DEFAULT_HEAL_AFTER_MINUTES, help="Proactive heal threshold in minutes (default: %(default)s)")
    parser.add_argument("--slot-minutes", type=int, default=DEFAULT_SLOT_MINUTES, help="Scheduled check cadence in minutes (default: %(default)s)")
    parser.add_argument("--cooldown-minutes", type=int, default=DEFAULT_COOLDOWN_MINUTES, help="Minimum minutes between watchdog dispatches (default: %(default)s)")
    parser.add_argument("--runs-file", type=Path, help="Offline JSON fixture of Uptime CI workflow runs (skips GitHub API GET)")
    parser.add_argument("--snapshot-runs-file", type=Path, help="Offline JSON fixture of Status data workflow runs")
    parser.add_argument("--snapshot-file", type=Path, help="Local status.json / status-v2.json snapshot to classify outages vs missed slots")
    parser.add_argument("--now", help="Override evaluation UTC timestamp (ISO-8601) for deterministic runs")
    parser.add_argument("--heal", action="store_true", help="Dispatch a self-healing run when freshness threshold is exceeded")
    parser.add_argument("--heal-snapshot", action="store_true", help="Also dispatch status-data.yml when snapshot publication lags Uptime CI")
    parser.add_argument("--dispatch-mode", choices=("workflow_dispatch", "repository_dispatch"), default="workflow_dispatch")
    parser.add_argument("--dry-run", action="store_true", help="Evaluate and report intended heal actions without sending any POST")
    parser.add_argument("--fail-on-stale", action="store_true", help="Exit 1 when freshness SLA is breached")
    parser.add_argument("--token-env", default="GITHUB_TOKEN", help="Environment variable holding a GitHub token (default: %(default)s)")
    parser.add_argument("--token-file", type=Path, help="Private file holding a GitHub token (mode must not be world-readable)")
    parser.add_argument("--json-output", type=Path, help="Write structured JSON report to this path")
    parser.add_argument("--summary-file", type=Path, help="Append Markdown summary to this path (e.g. GITHUB_STEP_SUMMARY)")
    return parser


def main(argv: list[str] | None = None, *, client_factory=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    validate_identifiers(args.repo, args.workflow, args.branch, args.event_type)
    validate_identifiers(args.repo, args.snapshot_workflow, args.branch, args.event_type)
    validate_window_parameters(
        sla_minutes=args.sla_minutes,
        heal_after_minutes=args.heal_after_minutes,
        slot_minutes=args.slot_minutes,
        cooldown_minutes=args.cooldown_minutes,
    )

    if args.now:
        now = parse_utc_timestamp(args.now)
        if now is None:
            raise WatchdogError("--now must be a valid timezone-aware ISO-8601 timestamp")
    else:
        now = dt.datetime.now(dt.timezone.utc)

    need_runs_api = args.runs_file is None and (args.snapshot_file is None or args.heal or args.heal_snapshot)
    need_snapshot_runs_api = args.heal_snapshot and args.snapshot_runs_file is None
    need_post = (args.heal or args.heal_snapshot) and not args.dry_run
    token = resolve_token(
        token_env=args.token_env,
        token_file=args.token_file,
        required=need_post,
    )

    client = None
    if need_runs_api or need_snapshot_runs_api or need_post:
        factory = client_factory or GitHubActionsClient
        client = factory(args.repo, token)

    run_analysis: RunAnalysis | None = None
    if args.runs_file is not None:
        raw_runs = load_runs_file(args.runs_file)
        run_analysis = analyze_workflow_runs(
            raw_runs,
            now,
            workflow=args.workflow,
            branch=args.branch,
            sla_minutes=args.sla_minutes,
            slot_minutes=args.slot_minutes,
            heal_after_minutes=args.heal_after_minutes,
            cooldown_minutes=args.cooldown_minutes,
        )
    elif args.snapshot_file is None or args.heal or args.heal_snapshot:
        assert client is not None
        raw_runs = client.list_workflow_runs(args.workflow, args.branch)
        run_analysis = analyze_workflow_runs(
            raw_runs,
            now,
            workflow=args.workflow,
            branch=args.branch,
            sla_minutes=args.sla_minutes,
            slot_minutes=args.slot_minutes,
            heal_after_minutes=args.heal_after_minutes,
            cooldown_minutes=args.cooldown_minutes,
        )

    snapshot_lag: SnapshotLagAssessment | None = None
    if run_analysis is not None and (args.snapshot_runs_file is not None or args.heal_snapshot):
        if args.snapshot_runs_file is not None:
            raw_snap_runs = load_runs_file(args.snapshot_runs_file)
        else:
            assert client is not None
            raw_snap_runs = client.list_workflow_runs(args.snapshot_workflow, args.branch, per_page=10)
        snapshot_lag = evaluate_snapshot_lag(
            run_analysis,
            raw_snap_runs,
            now,
            branch=args.branch,
            cooldown_minutes=args.cooldown_minutes,
        )

    snapshot_classification: SnapshotClassification | None = None
    if args.snapshot_file is not None:
        snapshot_data = load_snapshot_file(args.snapshot_file)
        snapshot_classification = classify_snapshot_incidents(
            snapshot_data,
            now,
            sla_minutes=args.sla_minutes,
            slot_minutes=args.slot_minutes,
        )

    heal_action: dict | None = None
    if args.heal or args.heal_snapshot:
        heal_action = {"action": "skipped", "detail": "heal not requested"}
        if args.heal and run_analysis is not None:
            if not run_analysis.should_dispatch:
                heal_action = {"action": "skipped", "detail": run_analysis.skip_reason or "not_eligible"}
            elif args.dry_run:
                heal_action = {
                    "action": "dry_run_would_dispatch",
                    "detail": f"{args.dispatch_mode} -> {args.workflow} ({args.branch})",
                }
            else:
                assert client is not None
                if args.dispatch_mode == "workflow_dispatch":
                    ok, detail = client.dispatch_workflow(args.workflow, args.branch)
                else:
                    ok, detail = client.dispatch_repository_event(args.event_type)
                heal_action = {
                    "action": "dispatched" if ok else "dispatch_failed",
                    "detail": detail,
                }

        if args.heal_snapshot and snapshot_lag is not None:
            if not snapshot_lag.should_dispatch:
                heal_action["snapshot_action"] = "skipped"
                heal_action["snapshot_detail"] = snapshot_lag.skip_reason or "not_eligible"
            elif args.dry_run:
                heal_action["snapshot_action"] = "dry_run_would_dispatch"
                heal_action["snapshot_detail"] = f"workflow_dispatch -> {args.snapshot_workflow} ({args.branch})"
            else:
                assert client is not None
                ok, detail = client.dispatch_workflow(args.snapshot_workflow, args.branch)
                heal_action["snapshot_action"] = "dispatched" if ok else "dispatch_failed"
                heal_action["snapshot_detail"] = detail

    report = {
        "schemaVersion": 1,
        "evaluated_at": format_utc(now),
        "repo": args.repo,
        "branch": args.branch,
        "run_analysis": asdict(run_analysis) if run_analysis is not None else None,
        "snapshot_lag": asdict(snapshot_lag) if snapshot_lag is not None else None,
        "snapshot_classification": asdict(snapshot_classification) if snapshot_classification is not None else None,
        "heal_action": heal_action,
    }

    markdown = format_markdown_summary(report)
    if args.json_output is not None:
        args.json_output.parent.mkdir(parents=True, exist_ok=True)
        args.json_output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if args.summary_file is not None:
        args.summary_file.parent.mkdir(parents=True, exist_ok=True)
        with args.summary_file.open("a", encoding="utf-8") as stream:
            stream.write(markdown)

    print(json.dumps(report, indent=2))

    dispatch_failed = bool(
        heal_action
        and (
            heal_action.get("action") == "dispatch_failed"
            or heal_action.get("snapshot_action") == "dispatch_failed"
        )
    )
    if dispatch_failed:
        return 2

    sla_breached = False
    if run_analysis is not None and run_analysis.freshness.sla_breached:
        sla_breached = True
    if snapshot_classification is not None and snapshot_classification.monitoring_stale:
        sla_breached = True

    if args.fail_on_stale and sla_breached:
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except WatchdogError as error:
        print(f"watchdog error: {error}", file=sys.stderr)
        sys.exit(2)
