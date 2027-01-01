import assert from "node:assert/strict";
import test from "node:test";
import { evaluateWorkerAction, handleScheduled } from "../examples/heartbeat/cloudflare-worker/worker.js";

const NOW = new Date("2026-12-30T12:00:00Z");

test("evaluateWorkerAction skips when latest run is within heal threshold", () => {
  const decision = evaluateWorkerAction(
    [{ id: 1, status: "completed", conclusion: "success", event: "schedule", head_branch: "master", run_started_at: "2026-12-30T11:52:00Z" }],
    NOW.getTime(),
    { branch: "master", healAfterMinutes: 15, cooldownMinutes: 5 },
  );
  assert.equal(decision.action, "skip");
  assert.equal(decision.reason, "within_heal_threshold");
});

test("evaluateWorkerAction skips when an active run is already queued or in_progress", () => {
  const decision = evaluateWorkerAction(
    [
      { id: 2, status: "queued", conclusion: null, event: "schedule", head_branch: "master", run_started_at: "2026-12-30T11:59:00Z" },
      { id: 1, status: "completed", conclusion: "success", event: "schedule", head_branch: "master", run_started_at: "2026-12-30T10:00:00Z" },
    ],
    NOW.getTime(),
  );
  assert.equal(decision.action, "skip");
  assert.equal(decision.reason, "active_run_in_progress");
});

test("evaluateWorkerAction skips during dispatch cooldown", () => {
  const decision = evaluateWorkerAction(
    [
      { id: 3, status: "completed", conclusion: "failure", event: "workflow_dispatch", head_branch: "master", created_at: "2026-12-30T11:57:00Z", run_started_at: "2026-12-30T11:57:10Z" },
      { id: 1, status: "completed", conclusion: "success", event: "schedule", head_branch: "master", run_started_at: "2026-12-30T10:00:00Z" },
    ],
    NOW.getTime(),
  );
  assert.equal(decision.action, "skip");
  assert.equal(decision.reason, "dispatch_cooldown_active");
});

test("evaluateWorkerAction dispatches when freshness threshold is exceeded", () => {
  const decision = evaluateWorkerAction(
    [{ id: 1, status: "completed", conclusion: "success", event: "schedule", head_branch: "master", run_started_at: "2026-12-30T11:30:00Z" }],
    NOW.getTime(),
  );
  assert.equal(decision.action, "dispatch");
  assert.equal(decision.reason, "freshness_threshold_exceeded");
  assert.equal(decision.ageMinutes, 30);
});

test("handleScheduled fails closed on missing token without calling fetch", async () => {
  let called = 0;
  const result = await handleScheduled({}, { fetchImpl: async () => { called += 1; }, now: NOW });
  assert.equal(result.ok, false);
  assert.equal(result.reason, "missing_token");
  assert.equal(called, 0);
});

test("handleScheduled sends at most one workflow_dispatch POST when stale", async () => {
  const calls = [];
  const fakeFetch = async (url, init) => {
    calls.push({ url, method: init.method, redirect: init.redirect, body: init.body ? JSON.parse(init.body) : null });
    if (init.method === "GET") {
      return {
        ok: true,
        status: 200,
        json: async () => ({
          workflow_runs: [
            { id: 10, status: "completed", conclusion: "success", event: "schedule", head_branch: "master", run_started_at: "2026-12-30T11:15:00Z" },
          ],
        }),
      };
    }
    return { ok: true, status: 204 };
  };

  const result = await handleScheduled(
    {
      GITHUB_TOKEN: "placeholder_offline_token",
      GITHUB_REPO: "Kitkitkittt/service-status",
      GITHUB_WORKFLOW: "uptime.yml",
      GITHUB_REF: "master",
      FRESHNESS_HEAL_AFTER_MINUTES: "15",
      COOLDOWN_MINUTES: "5",
    },
    { fetchImpl: fakeFetch, now: NOW },
  );

  assert.equal(result.ok, true);
  assert.equal(result.action, "dispatched");
  assert.equal(result.status, 204);
  assert.equal(calls.length, 2);
  assert.equal(calls[0].method, "GET");
  assert.equal(calls[0].redirect, "error");
  assert.equal(calls[1].method, "POST");
  assert.equal(calls[1].redirect, "error");
  assert.deepEqual(calls[1].body, { ref: "master" });
  assert.ok(calls[1].url.endsWith("/repos/Kitkitkittt/service-status/actions/workflows/uptime.yml/dispatches"));
});

test("handleScheduled does not retry failed POST dispatch", async () => {
  const calls = [];
  const fakeFetch = async (url, init) => {
    calls.push(init.method);
    if (init.method === "GET") {
      return { ok: true, status: 200, json: async () => ({ workflow_runs: [] }) };
    }
    return { ok: false, status: 503 };
  };

  const result = await handleScheduled(
    { GITHUB_TOKEN: "placeholder_offline_token" },
    { fetchImpl: fakeFetch, now: NOW },
  );
  assert.equal(result.ok, false);
  assert.equal(result.action, "dispatch_failed");
  assert.equal(result.status, 503);
  assert.deepEqual(calls, ["GET", "POST"]);
});
