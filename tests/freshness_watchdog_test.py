"""Comprehensive offline unit tests for scripts/freshness_watchdog.py (#84)."""

from __future__ import annotations

import contextlib
import datetime as dt
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
import urllib.error

ROOT = Path(__file__).resolve().parents[1]
WATCHDOG_PATH = ROOT / "scripts/freshness_watchdog.py"
spec = importlib.util.spec_from_file_location("freshness_watchdog", WATCHDOG_PATH)
watchdog = importlib.util.module_from_spec(spec)
assert spec and spec.loader
import sys
sys.modules[spec.name] = watchdog
spec.loader.exec_module(watchdog)


class FakeHTTPResponse:
    def __init__(self, status: int = 200, body: bytes = b"{}"):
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


class SequencedOpener:
    """Deterministic fake urllib opener supporting queued responses or exceptions."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def open(self, request, timeout=None):
        body = json.loads(request.data.decode("utf-8")) if request.data else None
        self.calls.append(
            {
                "method": request.get_method(),
                "url": request.full_url,
                "headers": dict(request.header_items()),
                "body": body,
                "timeout": timeout,
            }
        )
        if not self.outcomes:
            raise AssertionError("Unexpected extra HTTP call")
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def make_run(
    run_id: int,
    started_at: str,
    *,
    status: str = "completed",
    conclusion: str | None = "success",
    event: str = "schedule",
    head_branch: str = "master",
    created_at: str | None = None,
    updated_at: str | None = None,
) -> dict:
    return {
        "id": run_id,
        "event": event,
        "status": status,
        "conclusion": conclusion,
        "head_branch": head_branch,
        "head_sha": "a" * 40,
        "created_at": created_at or started_at,
        "run_started_at": started_at,
        "updated_at": updated_at or started_at,
    }


class FreshnessWindowTest(unittest.TestCase):
    def setUp(self):
        self.now = dt.datetime(2026, 12, 30, 12, 0, 0, tzinfo=dt.timezone.utc)

    def test_exact_freshness_boundaries_and_missed_slots(self):
        # 0 minutes old -> fresh, 0 missed slots
        zero = watchdog.evaluate_freshness_window("2026-12-30T12:00:00Z", self.now)
        self.assertEqual(zero.state, "fresh")
        self.assertFalse(zero.sla_breached)
        self.assertFalse(zero.needs_heal)
        self.assertEqual(zero.missed_slots, 0)

        # 14m 59s -> still fresh, no heal needed yet
        under_heal = watchdog.evaluate_freshness_window("2026-12-30T11:45:01Z", self.now)
        self.assertEqual(under_heal.state, "fresh")
        self.assertFalse(under_heal.needs_heal)
        self.assertFalse(under_heal.sla_breached)
        self.assertEqual(under_heal.missed_slots, 1)

        # 15m 00s -> approaching SLA, proactive heal requested, SLA not yet breached
        at_heal = watchdog.evaluate_freshness_window("2026-12-30T11:45:00Z", self.now)
        self.assertEqual(at_heal.state, "approaching_sla")
        self.assertTrue(at_heal.needs_heal)
        self.assertFalse(at_heal.sla_breached)
        self.assertEqual(at_heal.missed_slots, 2)

        # Exact 20m 00s -> boundary matches uptime-bars.js (age > 20 min is stale)
        at_sla = watchdog.evaluate_freshness_window("2026-12-30T11:40:00Z", self.now)
        self.assertEqual(at_sla.state, "approaching_sla")
        self.assertFalse(at_sla.sla_breached)
        self.assertTrue(at_sla.needs_heal)
        self.assertEqual(at_sla.missed_slots, 3)

        # 20m 01s -> SLA breached (stale_monitoring)
        over_sla = watchdog.evaluate_freshness_window("2026-12-30T11:39:59Z", self.now)
        self.assertEqual(over_sla.state, "stale_monitoring")
        self.assertEqual(over_sla.reason, "freshness_sla_exceeded")
        self.assertTrue(over_sla.sla_breached)
        self.assertTrue(over_sla.needs_heal)
        self.assertEqual(over_sla.missed_slots, 3)

        # 6-hour gap (matching observed #84 multi-hour cron drops)
        six_hours = watchdog.evaluate_freshness_window("2026-12-30T06:00:00Z", self.now)
        self.assertEqual(six_hours.state, "stale_monitoring")
        self.assertTrue(six_hours.sla_breached)
        self.assertEqual(six_hours.age_minutes, 360.0)
        self.assertEqual(six_hours.missed_slots, 71)

    def test_missing_invalid_and_future_skewed_timestamps(self):
        missing = watchdog.evaluate_freshness_window(None, self.now)
        self.assertEqual(missing.state, "monitoring_unknown")
        self.assertEqual(missing.reason, "no_successful_observation")
        self.assertTrue(missing.sla_breached)
        self.assertTrue(missing.needs_heal)

        invalid = watchdog.evaluate_freshness_window("2026-12-30T11:55:00", self.now)  # naive timestamp
        self.assertEqual(invalid.state, "monitoring_unknown")
        self.assertEqual(invalid.reason, "invalid_observation_timestamp")
        self.assertFalse(invalid.needs_heal)

        # 30s ahead is tolerated as minor clock jitter and clamped to 0s fresh
        small_skew = watchdog.evaluate_freshness_window("2026-12-30T12:00:30Z", self.now)
        self.assertEqual(small_skew.state, "fresh")
        self.assertEqual(small_skew.age_seconds, 0)

        # 120s ahead exceeds future skew tolerance -> monitoring_unknown, no heal dispatch
        large_skew = watchdog.evaluate_freshness_window("2026-12-30T12:02:00Z", self.now)
        self.assertEqual(large_skew.state, "monitoring_unknown")
        self.assertEqual(large_skew.reason, "clock_skew_future_timestamp")
        self.assertTrue(large_skew.sla_breached)
        self.assertFalse(large_skew.needs_heal)

    def test_invalid_window_parameters_rejected(self):
        with self.assertRaises(watchdog.WatchdogError):
            watchdog.evaluate_freshness_window("2026-12-30T11:55:00Z", self.now, sla_minutes=4, slot_minutes=5)
        with self.assertRaises(watchdog.WatchdogError):
            watchdog.evaluate_freshness_window("2026-12-30T11:55:00Z", self.now, sla_minutes=20, heal_after_minutes=25)


class StaleRunDetectionTest(unittest.TestCase):
    def setUp(self):
        self.now = dt.datetime(2026, 12, 30, 12, 0, 0, tzinfo=dt.timezone.utc)

    def test_healthy_five_minute_cadence_skips_dispatch(self):
        runs = [
            make_run(103, "2026-12-30T11:57:00Z"),
            make_run(102, "2026-12-30T11:52:00Z"),
            make_run(101, "2026-12-30T11:47:00Z"),
        ]
        analysis = watchdog.analyze_workflow_runs(runs, self.now)
        self.assertEqual(analysis.freshness.state, "fresh")
        self.assertEqual(analysis.scheduler_diagnosis, "healthy")
        self.assertFalse(analysis.should_dispatch)
        self.assertEqual(analysis.skip_reason, "within_heal_threshold")
        self.assertEqual(analysis.max_observed_gap_minutes, 5.0)
        self.assertEqual(analysis.gaps_exceeding_sla, 0)

    def test_multi_hour_cron_gap_detected_and_eligible_for_heal(self):
        # Mirrors actual observed multi-hour gaps on status-data branch.
        runs = [
            make_run(202, "2026-12-30T10:16:57Z"),
            make_run(201, "2026-12-30T04:04:04Z"),
            make_run(200, "2026-12-29T22:31:07Z"),
        ]
        analysis = watchdog.analyze_workflow_runs(runs, self.now)
        self.assertEqual(analysis.freshness.state, "stale_monitoring")
        self.assertTrue(analysis.freshness.sla_breached)
        self.assertEqual(analysis.scheduler_diagnosis, "cron_schedule_gap")
        self.assertTrue(analysis.should_dispatch)
        self.assertIsNone(analysis.skip_reason)
        self.assertEqual(analysis.gaps_exceeding_sla, 2)
        self.assertGreater(analysis.max_observed_gap_minutes, 300)

    def test_active_run_suppresses_duplicate_dispatch(self):
        runs = [
            make_run(302, "2026-12-30T11:59:00Z", status="in_progress", conclusion=None),
            make_run(301, "2026-12-30T11:20:00Z"),
        ]
        analysis = watchdog.analyze_workflow_runs(runs, self.now)
        self.assertTrue(analysis.freshness.sla_breached)
        self.assertEqual(analysis.scheduler_diagnosis, "run_in_progress")
        self.assertFalse(analysis.should_dispatch)
        self.assertEqual(analysis.skip_reason, "active_run_in_progress")
        self.assertEqual(analysis.active_run_ids, [302])

    def test_recent_dispatch_cooldown_suppresses_retrigger(self):
        for event_name in ("workflow_dispatch", "repository_dispatch"):
            with self.subTest(event=event_name):
                runs = [
                    make_run(
                        402,
                        "2026-12-30T11:57:00Z",
                        status="completed",
                        conclusion="failure",
                        event=event_name,
                    ),
                    make_run(401, "2026-12-30T11:10:00Z"),
                ]
                analysis = watchdog.analyze_workflow_runs(runs, self.now)
                self.assertEqual(analysis.scheduler_diagnosis, "workflow_execution_failure")
                self.assertFalse(analysis.should_dispatch)
                self.assertEqual(analysis.skip_reason, "dispatch_cooldown_active")
                self.assertEqual(analysis.recent_dispatch_ids, [402])

    def test_workflow_execution_failure_diagnosed_separately_from_cron_gap(self):
        runs = [
            make_run(502, "2026-12-30T11:50:00Z", status="completed", conclusion="timed_out", event="schedule"),
            make_run(501, "2026-12-30T11:25:00Z"),
        ]
        analysis = watchdog.analyze_workflow_runs(runs, self.now)
        self.assertEqual(analysis.scheduler_diagnosis, "workflow_execution_failure")
        self.assertEqual(analysis.latest_failure.id, 502)
        self.assertTrue(analysis.should_dispatch)

    def test_branch_filtering_ignores_non_master_runs(self):
        runs = [
            make_run(602, "2026-12-30T11:58:00Z", head_branch="feature/unrelated"),
            make_run(601, "2026-12-30T11:10:00Z", head_branch="master"),
        ]
        analysis = watchdog.analyze_workflow_runs(runs, self.now, branch="master")
        self.assertEqual(analysis.latest_success.id, 601)
        self.assertTrue(analysis.freshness.sla_breached)
        self.assertTrue(analysis.should_dispatch)

    def test_snapshot_publication_lag_detection_and_suppression(self):
        uptime_runs = [make_run(701, "2026-12-30T11:50:00Z", updated_at="2026-12-30T11:52:00Z")]
        uptime_analysis = watchdog.analyze_workflow_runs(uptime_runs, self.now)

        # Snapshot succeeded only at 11:20 (before 11:50 Uptime CI) and >5m elapsed since completion
        lagging = watchdog.evaluate_snapshot_lag(
            uptime_analysis,
            [make_run(801, "2026-12-30T11:20:00Z")],
            self.now,
        )
        self.assertTrue(lagging.lagging)
        self.assertTrue(lagging.should_dispatch)
        self.assertEqual(lagging.reason, "snapshot_lags_latest_uptime_run")

        # Snapshot already published after 11:50 -> up to date
        fresh_snap = watchdog.evaluate_snapshot_lag(
            uptime_analysis,
            [make_run(802, "2026-12-30T11:52:30Z")],
            self.now,
        )
        self.assertFalse(fresh_snap.lagging)
        self.assertFalse(fresh_snap.should_dispatch)

        # Active snapshot run suppresses duplicate dispatch
        active_snap = watchdog.evaluate_snapshot_lag(
            uptime_analysis,
            [
                make_run(803, "2026-12-30T11:58:00Z", status="in_progress", conclusion=None),
                make_run(801, "2026-12-30T11:20:00Z"),
            ],
            self.now,
        )
        self.assertTrue(active_snap.lagging)
        self.assertFalse(active_snap.should_dispatch)
        self.assertEqual(active_snap.skip_reason, "active_snapshot_run_in_progress")


class OutageVsMissedSlotSeparationTest(unittest.TestCase):
    def setUp(self):
        self.now = dt.datetime(2026, 12, 30, 12, 0, 0, tzinfo=dt.timezone.utc)

    def _snapshot(self, checks, monitor_started_at="2026-12-30T11:55:00Z"):
        return {
            "schemaVersion": 2,
            "sourceSha": "b" * 40,
            "monitor": {"runId": 99, "sourceSha": "b" * 40, "startedAt": monitor_started_at}
            if monitor_started_at is not None
            else None,
            "checks": checks,
        }

    def test_stale_up_checks_classify_as_missed_observation_not_outage(self):
        snap = self._snapshot(
            [
                {"slug": "vnibb-dashboard", "name": "VNIBB Dashboard", "group": "vnibb", "status": "up", "lastEvidenceAt": "2026-12-30T10:15:00Z"},
                {"slug": "langfuse-readiness", "name": "Langfuse Readiness", "group": "langfuse", "status": "up", "lastEvidenceAt": "2026-12-30T10:15:00Z"},
            ],
            monitor_started_at="2026-12-30T10:15:00Z",
        )
        result = watchdog.classify_snapshot_incidents(snap, self.now)
        self.assertEqual(result.incident_class, "missed_observation")
        self.assertTrue(result.monitoring_stale)
        self.assertEqual(result.confirmed_service_outages, [])
        self.assertEqual(result.missed_observations, ["vnibb-dashboard", "langfuse-readiness"])
        self.assertEqual(result.checks[0].kind, "missed_observation")
        self.assertEqual(result.checks[0].missed_slots, 20)

    def test_fresh_down_check_classifies_as_confirmed_service_outage(self):
        snap = self._snapshot(
            [
                {"slug": "9-router-api-health", "name": "9Router API Health", "group": "9router", "status": "down", "lastEvidenceAt": "2026-12-30T11:56:00Z"},
                {"slug": "vnibb-dashboard", "name": "VNIBB Dashboard", "group": "vnibb", "status": "up", "lastEvidenceAt": "2026-12-30T11:56:00Z"},
            ],
        )
        result = watchdog.classify_snapshot_incidents(snap, self.now)
        self.assertEqual(result.incident_class, "service_outage")
        self.assertFalse(result.monitoring_stale)
        self.assertEqual(result.confirmed_service_outages, ["9-router-api-health"])
        self.assertEqual(result.missed_observations, [])
        self.assertEqual(result.healthy_checks, ["vnibb-dashboard"])

    def test_mixed_confirmed_outage_and_missed_slot_never_conflated(self):
        snap = self._snapshot(
            [
                {"slug": "tele-proxy-api-health", "name": "Tele-proxy API Health", "group": "tele-proxy", "status": "down", "lastEvidenceAt": "2026-12-30T11:58:00Z"},
                {"slug": "grafana-api-health", "name": "Grafana API Health", "group": "grafana", "status": "up", "lastEvidenceAt": "2026-12-30T11:00:00Z"},
                {"slug": "langfuse-liveness", "name": "Langfuse Liveness", "group": "langfuse", "status": "down", "lastEvidenceAt": "2026-12-30T11:00:00Z"},
                {"slug": "chords-lab", "name": "Chords Lab", "group": "other-projects", "status": "unknown", "lastEvidenceAt": None},
            ],
        )
        result = watchdog.classify_snapshot_incidents(snap, self.now)
        self.assertEqual(result.incident_class, "service_outage")
        self.assertTrue(result.monitoring_stale)
        self.assertEqual(result.confirmed_service_outages, ["tele-proxy-api-health"])
        self.assertEqual(result.missed_observations, ["grafana-api-health"])
        self.assertEqual(result.stale_outage_observations, ["langfuse-liveness"])
        self.assertEqual(result.pending_observations, ["chords-lab"])

    def test_stale_outage_alone_is_not_reported_as_confirmed_fresh_outage(self):
        snap = self._snapshot(
            [
                {"slug": "gampo-simulator", "name": "Gampo Simulator", "group": "gampo", "status": "down", "lastEvidenceAt": "2026-12-30T11:00:00Z"},
            ],
            monitor_started_at="2026-12-30T11:00:00Z",
        )
        result = watchdog.classify_snapshot_incidents(snap, self.now)
        self.assertEqual(result.incident_class, "missed_observation")
        self.assertEqual(result.confirmed_service_outages, [])
        self.assertEqual(result.stale_outage_observations, ["gampo-simulator"])

    def test_fresh_operational_and_degraded_and_pending_states(self):
        op = watchdog.classify_snapshot_incidents(
            self._snapshot([{"slug": "vnibb-dashboard", "name": "VNIBB", "group": "vnibb", "status": "up", "lastEvidenceAt": "2026-12-30T11:55:00Z"}]),
            self.now,
        )
        self.assertEqual(op.incident_class, "operational")
        self.assertFalse(op.monitoring_stale)

        deg = watchdog.classify_snapshot_incidents(
            self._snapshot([{"slug": "vnibb-dashboard", "name": "VNIBB", "group": "vnibb", "status": "degraded", "lastEvidenceAt": "2026-12-30T11:55:00Z"}]),
            self.now,
        )
        self.assertEqual(deg.incident_class, "service_degraded")
        self.assertEqual(deg.confirmed_service_degraded, ["vnibb-dashboard"])

        pending = watchdog.classify_snapshot_incidents(
            self._snapshot([{"slug": "vnibb-dashboard", "name": "VNIBB", "group": "vnibb", "status": "unknown", "lastEvidenceAt": None}], monitor_started_at=None),
            self.now,
        )
        self.assertEqual(pending.incident_class, "monitoring_unknown")
        self.assertEqual(pending.confirmed_service_outages, [])


class HTTPClientAndCLITest(unittest.TestCase):
    def test_get_retries_transient_503_then_succeeds(self):
        err_503 = urllib.error.HTTPError("https://api.github.com/x", 503, "Unavailable", {}, io.BytesIO(b"secret-body"))
        opener = SequencedOpener([err_503, FakeHTTPResponse(200, json.dumps({"workflow_runs": []}).encode())])
        sleeps = []
        client = watchdog.GitHubActionsClient(
            "Kitkitkittt/service-status",
            token="test_placeholder_tok",
            opener=opener,
            sleeper=sleeps.append,
        )
        runs = client.list_workflow_runs("uptime.yml", "master")
        self.assertEqual(runs, [])
        self.assertEqual(len(opener.calls), 2)
        self.assertEqual(sleeps, [1.0])

    def test_get_fails_fast_on_401_without_leaking_token_or_body(self):
        err_401 = urllib.error.HTTPError("https://api.github.com/x", 401, "Unauthorized", {}, io.BytesIO(b"sensitive_payload"))
        opener = SequencedOpener([err_401])
        client = watchdog.GitHubActionsClient(
            "Kitkitkittt/service-status",
            token="secret_tok_do_not_leak",
            opener=opener,
            sleeper=lambda _: None,
        )
        with self.assertRaises(watchdog.WatchdogError) as ctx:
            client.list_workflow_runs("uptime.yml", "master")
        self.assertEqual(len(opener.calls), 1)
        self.assertNotIn("secret_tok_do_not_leak", str(ctx.exception))
        self.assertNotIn("sensitive_payload", str(ctx.exception))

    def test_post_dispatches_at_most_once_and_never_retries(self):
        opener_ok = SequencedOpener([FakeHTTPResponse(204, b"")])
        client_ok = watchdog.GitHubActionsClient("Kitkitkittt/service-status", token="tok", opener=opener_ok)
        ok, detail = client_ok.dispatch_workflow("uptime.yml", "master")
        self.assertTrue(ok)
        self.assertIn("204", detail)
        self.assertEqual(len(opener_ok.calls), 1)
        self.assertEqual(opener_ok.calls[0]["method"], "POST")
        self.assertEqual(opener_ok.calls[0]["body"], {"ref": "master"})

        opener_repo = SequencedOpener([FakeHTTPResponse(204, b"")])
        client_repo = watchdog.GitHubActionsClient("Kitkitkittt/service-status", token="tok", opener=opener_repo)
        ok_repo, _ = client_repo.dispatch_repository_event("uptime")
        self.assertTrue(ok_repo)
        self.assertEqual(opener_repo.calls[0]["body"], {"event_type": "uptime"})

        err_502 = urllib.error.HTTPError("https://api.github.com/x", 502, "Bad Gateway", {}, None)
        opener_fail = SequencedOpener([err_502])
        client_fail = watchdog.GitHubActionsClient("Kitkitkittt/service-status", token="tok", opener=opener_fail)
        ok_fail, detail_fail = client_fail.dispatch_workflow("uptime.yml", "master")
        self.assertFalse(ok_fail)
        self.assertIn("ambiguous_response", detail_fail)
        self.assertEqual(len(opener_fail.calls), 1)

    def test_token_file_permission_enforcement(self):
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "token-good"
            good.write_text("placeholder_token_value\n", encoding="utf-8")
            good.chmod(0o600)
            self.assertEqual(watchdog.read_token_from_file(good), "placeholder_token_value")

            world = Path(tmp) / "token-world"
            world.write_text("placeholder_token_value\n", encoding="utf-8")
            world.chmod(0o644)
            with self.assertRaises(watchdog.WatchdogError):
                watchdog.read_token_from_file(world)

    def test_cli_offline_end_to_end_dry_run_and_fail_on_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            runs_file = tmp_path / "runs.json"
            snap_runs_file = tmp_path / "snap-runs.json"
            snap_file = tmp_path / "status-v2.json"
            json_out = tmp_path / "report.json"
            summary_out = tmp_path / "summary.md"

            runs_file.write_text(json.dumps({"workflow_runs": [make_run(10, "2026-12-30T10:00:00Z")]}), encoding="utf-8")
            snap_runs_file.write_text(json.dumps({"workflow_runs": [make_run(20, "2026-12-30T09:00:00Z")]}), encoding="utf-8")
            snap_file.write_text(
                json.dumps(
                    {
                        "schemaVersion": 2,
                        "sourceSha": "c" * 40,
                        "monitor": {"runId": 10, "sourceSha": "c" * 40, "startedAt": "2026-12-30T10:00:00Z"},
                        "checks": [
                            {"slug": "vnibb-dashboard", "name": "VNIBB Dashboard", "group": "vnibb", "status": "up", "lastEvidenceAt": "2026-12-30T10:00:00Z"},
                        ],
                    }
                ),
                encoding="utf-8",
            )

            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                rc = watchdog.main(
                    [
                        "--runs-file", str(runs_file),
                        "--snapshot-runs-file", str(snap_runs_file),
                        "--snapshot-file", str(snap_file),
                        "--now", "2026-12-30T12:00:00Z",
                        "--heal", "--heal-snapshot", "--dry-run", "--fail-on-stale",
                        "--json-output", str(json_out),
                        "--summary-file", str(summary_out),
                    ]
                )
            self.assertEqual(rc, 1)
            report = json.loads(json_out.read_text(encoding="utf-8"))
            self.assertEqual(report["run_analysis"]["scheduler_diagnosis"], "cron_schedule_gap")
            self.assertEqual(report["snapshot_classification"]["incident_class"], "missed_observation")
            self.assertEqual(report["heal_action"]["action"], "dry_run_would_dispatch")
            self.assertEqual(report["heal_action"]["snapshot_action"], "dry_run_would_dispatch")
            md = summary_out.read_text(encoding="utf-8")
            self.assertIn("Outage vs Missed-Observation Separation", md)
            self.assertIn("missed_observation", md)

    def test_cli_live_heal_dispatches_via_injected_client(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs_file = Path(tmp) / "runs.json"
            runs_file.write_text(json.dumps([make_run(11, "2026-12-30T11:30:00Z")]), encoding="utf-8")
            opener = SequencedOpener([FakeHTTPResponse(204, b"")])

            def fake_factory(repo, token):
                return watchdog.GitHubActionsClient(repo, token=token, opener=opener)

            saved = os.environ.get("GITHUB_TOKEN")
            os.environ["GITHUB_TOKEN"] = "offline_fake_token"
            try:
                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    rc = watchdog.main(
                        [
                            "--runs-file", str(runs_file),
                            "--now", "2026-12-30T12:00:00Z",
                            "--heal",
                            "--dispatch-mode", "workflow_dispatch",
                        ],
                        client_factory=fake_factory,
                    )
            finally:
                if saved is None:
                    os.environ.pop("GITHUB_TOKEN", None)
                else:
                    os.environ["GITHUB_TOKEN"] = saved

            self.assertEqual(rc, 0)
            self.assertEqual(len(opener.calls), 1)
            self.assertTrue(opener.calls[0]["url"].endswith("/actions/workflows/uptime.yml/dispatches"))
            report = json.loads(stdout.getvalue())
            self.assertEqual(report["heal_action"]["action"], "dispatched")


if __name__ == "__main__":
    unittest.main()
