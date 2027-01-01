"""Workflow YAML lint, concurrency/timeout hygiene, and public-repo safety checks (#84)."""

from __future__ import annotations

import hashlib
from pathlib import Path
import re
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS_DIR = ROOT / ".github/workflows"
UPPTIME_WRITER_WORKFLOWS = ("uptime.yml", "response-time.yml", "summary.yml", "graphs.yml")
DAILY_SCHEDULE_WORKFLOWS = ("response-time.yml", "summary.yml", "graphs.yml", "site.yml")
CRON_FIELD = re.compile(r"^[\d*,/-]+$")

# Zero-secret / public-repo hygiene patterns (applied to workflow/script/template files).
FORBIDDEN_PUBLIC_PATTERNS = (
    ("GitHub token literal", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("Fine-grained GitHub PAT", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("Private key PEM block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("Local sandbox host path", re.compile(r"/home/sandbox-\d+")),
    ("RFC1918 / Tailscale private IP", re.compile(r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3})\b")),
)


def load_workflow(name: str) -> dict:
    # BaseLoader keeps "on" as string key instead of YAML 1.1 boolean True.
    return yaml.load((WORKFLOWS_DIR / name).read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


class WorkflowHygieneTest(unittest.TestCase):
    def test_all_workflows_parse_and_have_bounded_timeouts_and_concurrency(self):
        workflow_files = sorted(WORKFLOWS_DIR.glob("*.yml"))
        self.assertGreaterEqual(len(workflow_files), 7)

        for path in workflow_files:
            raw_text = path.read_text(encoding="utf-8")
            doc = yaml.load(raw_text, Loader=yaml.BaseLoader)
            self.assertIsInstance(doc, dict, f"{path.name} did not parse to a mapping")
            self.assertIn("name", doc, f"{path.name} missing name")
            self.assertIn("on", doc, f"{path.name} missing triggers")
            self.assertIn("jobs", doc, f"{path.name} missing jobs")
            self.assertTrue(doc["jobs"], f"{path.name} has empty jobs")

            workflow_concurrency = doc.get("concurrency")
            for job_id, job in doc["jobs"].items():
                with self.subTest(workflow=path.name, job=job_id):
                    timeout_raw = job.get("timeout-minutes")
                    self.assertIsNotNone(timeout_raw, f"{path.name}:{job_id} missing timeout-minutes")
                    timeout = int(timeout_raw)
                    self.assertGreaterEqual(timeout, 1)
                    self.assertLessEqual(timeout, 30, f"{path.name}:{job_id} timeout too generous ({timeout}m)")

                    job_concurrency = job.get("concurrency") or workflow_concurrency
                    self.assertIsInstance(job_concurrency, dict, f"{path.name}:{job_id} missing concurrency")
                    self.assertTrue(job_concurrency.get("group"), f"{path.name}:{job_id} empty concurrency.group")

    def test_concurrency_isolation_prevents_site_builds_blocking_uptime(self):
        uptime = load_workflow("uptime.yml")
        site = load_workflow("site.yml")
        watchdog = load_workflow("freshness-watchdog.yml")
        status_data = load_workflow("status-data.yml")

        uptime_group = uptime["concurrency"]["group"]
        site_group = site["concurrency"]["group"]
        watchdog_group = watchdog["concurrency"]["group"]
        publish_group = status_data["jobs"]["publish"]["concurrency"]["group"]

        # Master-writing Upptime workflows serialize cleanly on one group without cancelling in-progress runs.
        for name in UPPTIME_WRITER_WORKFLOWS:
            wf = load_workflow(name)
            self.assertEqual(wf["concurrency"]["group"], uptime_group, f"{name} drifted from upptime writer group")
            self.assertEqual(wf["concurrency"]["cancel-in-progress"], "false", f"{name} must not cancel active git writers")

        # Static Site CI, Freshness Watchdog, and Status data publish must NEVER contend with Uptime CI.
        self.assertNotEqual(site_group, uptime_group)
        self.assertNotEqual(watchdog_group, uptime_group)
        self.assertNotEqual(publish_group, uptime_group)
        self.assertNotEqual(watchdog_group, publish_group)

    def test_cron_schedules_are_valid_off_peak_and_non_colliding(self):
        upptimerc = yaml.safe_load((ROOT / ".upptimerc.yml").read_text(encoding="utf-8"))
        uptime = load_workflow("uptime.yml")
        uptime_crons = [entry["cron"] for entry in uptime["on"]["schedule"]]
        self.assertEqual(uptime_crons, [upptimerc["workflowSchedule"]["uptime"]])

        daily_crons = {}
        for path in sorted(WORKFLOWS_DIR.glob("*.yml")):
            doc = load_workflow(path.name)
            schedules = doc.get("on", {}).get("schedule") or []
            for entry in schedules:
                expr = entry["cron"]
                fields = expr.split()
                self.assertEqual(len(fields), 5, f"{path.name} cron must have 5 fields: {expr!r}")
                for field in fields:
                    self.assertRegex(field, CRON_FIELD, f"{path.name} invalid cron token {field!r}")
                # Avoid top-of-hour :00 spikes that worsen GitHub Actions cron throttling.
                self.assertNotEqual(fields[0], "0", f"{path.name} uses peak :00 minute cron: {expr!r}")
                if path.name in DAILY_SCHEDULE_WORKFLOWS:
                    self.assertNotIn(expr, daily_crons.values(), f"Daily cron collision with {path.name}: {expr!r}")
                    daily_crons[path.name] = expr

    def test_upptime_workflows_preserve_integrity_gates_and_manifest_digest(self):
        manifest_bytes = (ROOT / ".github/actions/upptime-v1.manifest.json").read_bytes()
        actual_sha = hashlib.sha256(manifest_bytes).hexdigest()
        recorded_sha = (ROOT / ".github/actions/upptime-v1.manifest.json.sha256").read_text(encoding="utf-8").strip()
        self.assertEqual(actual_sha, recorded_sha)

        for name in UPPTIME_WRITER_WORKFLOWS:
            raw = (WORKFLOWS_DIR / name).read_text(encoding="utf-8")
            doc = load_workflow(name)
            self.assertEqual(doc["jobs"]["release"]["env"]["UPPTIME_V1_MANIFEST_SHA256"], actual_sha)
            self.assertIn("GITHUB_REF_PROTECTED", raw)
            self.assertIn("verify_upptime_revision.sh", raw)
            self.assertIn("verify_action_package.py", raw)

    def test_freshness_watchdog_workflow_is_strictly_zero_secret_and_scoped(self):
        raw = (WORKFLOWS_DIR / "freshness-watchdog.yml").read_text(encoding="utf-8")
        doc = load_workflow("freshness-watchdog.yml")

        # Strictly zero custom secrets; uses only built-in github.token.
        self.assertNotIn("secrets.", raw)
        self.assertIn("github.token", raw)
        self.assertEqual(doc["permissions"], {"contents": "read", "actions": "write"})
        self.assertIn("Kitkitkittt/service-status", doc["jobs"]["watchdog"]["if"])
        self.assertIn("refs/heads/master", doc["jobs"]["watchdog"]["if"])
        self.assertIn("workflow_dispatch", doc["on"])
        self.assertIn("schedule", doc["on"])
        # Ensure safe boolean fallback (no `A && B || 'true'` trap).
        self.assertNotIn("inputs.auto_heal || 'true'", raw)
        self.assertIn("scripts/freshness_watchdog.py", raw)

    def test_retired_upptime_template_workflows_remain_absent(self):
        self.assertFalse((WORKFLOWS_DIR / "update-template.yml").exists())
        self.assertFalse((WORKFLOWS_DIR / "setup.yml").exists())

    def test_public_hygiene_zero_secrets_or_private_host_paths_in_new_files(self):
        targets = (
            list(WORKFLOWS_DIR.glob("*.yml"))
            + [
                ROOT / "scripts/freshness_watchdog.py",
                ROOT / "docs/freshness-architecture.md",
            ]
            + sorted((ROOT / "examples/heartbeat").rglob("*"))
        )
        checked = 0
        for path in targets:
            if not path.is_file():
                continue
            checked += 1
            text = path.read_text(encoding="utf-8")
            for label, pattern in FORBIDDEN_PUBLIC_PATTERNS:
                self.assertIsNone(
                    pattern.search(text),
                    f"Forbidden {label} found in {path.relative_to(ROOT)}",
                )
        self.assertGreaterEqual(checked, 13)


if __name__ == "__main__":
    unittest.main()
