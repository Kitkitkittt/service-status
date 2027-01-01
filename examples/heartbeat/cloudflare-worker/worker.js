/**
 * Zero-secret Cloudflare Worker Cron Trigger for service-status (#84).
 *
 * Checks the latest Uptime CI workflow runs on GitHub Actions and dispatches
 * at most one bounded `workflow_dispatch` event when no run is active, no
 * recent dispatch is inside the cooldown window, and the latest successful run
 * exceeds `FRESHNESS_HEAL_AFTER_MINUTES` (default 15 min, ahead of the 20 min
 * freshness SLA).
 *
 * Secrets:
 *   Set `GITHUB_TOKEN` (fine-grained PAT with Actions: Read and write only) via:
 *     wrangler secret put GITHUB_TOKEN
 *   Never place tokens in wrangler.toml or source files.
 */

const ACTIVE_STATUSES = new Set(["queued", "in_progress", "waiting", "pending", "requested"]);
const DISPATCH_EVENTS = new Set(["workflow_dispatch", "repository_dispatch"]);
const REPO_PATTERN = /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/;
const WORKFLOW_PATTERN = /^[A-Za-z0-9_.-]+\.ya?ml$/;
const BRANCH_PATTERN = /^[A-Za-z0-9._/-]{1,128}$/;
const FUTURE_SKEW_MS = 60 * 1000;
const REQUEST_TIMEOUT_MS = 10 * 1000;

function parsePositiveInt(value, fallback) {
  const parsed = Number.parseInt(String(value ?? ""), 10);
  return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : fallback;
}

function parseTimestamp(value) {
  if (typeof value !== "string" || !value.trim()) return null;
  const ms = Date.parse(value);
  return Number.isFinite(ms) ? ms : null;
}

function evaluateWorkerAction(runs, nowMs, options = {}) {
  const branch = options.branch || "master";
  const healAfterMinutes = parsePositiveInt(options.healAfterMinutes, 15);
  const cooldownMinutes = parsePositiveInt(options.cooldownMinutes, 5);
  const healAfterMs = healAfterMinutes * 60 * 1000;
  const cooldownMs = cooldownMinutes * 60 * 1000;

  const list = Array.isArray(runs)
    ? runs.filter((run) => run && typeof run === "object" && (!run.head_branch || run.head_branch === branch))
    : [];

  const active = list.filter((run) => ACTIVE_STATUSES.has(run.status));
  if (active.length > 0) {
    return {
      action: "skip",
      reason: "active_run_in_progress",
      activeRunIds: active.map((run) => run.id).filter(Number.isSafeInteger),
    };
  }

  const recentDispatch = list.find((run) => {
    if (!DISPATCH_EVENTS.has(run.event)) return false;
    const createdMs = parseTimestamp(run.created_at) ?? parseTimestamp(run.run_started_at);
    if (createdMs === null) return false;
    const age = nowMs - createdMs;
    return age >= -FUTURE_SKEW_MS && age < cooldownMs;
  });
  if (recentDispatch) {
    return {
      action: "skip",
      reason: "dispatch_cooldown_active",
      recentDispatchId: recentDispatch.id ?? null,
    };
  }

  const successes = list
    .filter((run) => run.status === "completed" && run.conclusion === "success")
    .map((run) => ({
      run,
      startedMs: parseTimestamp(run.run_started_at) ?? parseTimestamp(run.created_at),
    }))
    .filter((entry) => entry.startedMs !== null)
    .sort((a, b) => b.startedMs - a.startedMs || (b.run.id ?? 0) - (a.run.id ?? 0));

  if (successes.length === 0) {
    return {
      action: "dispatch",
      reason: "no_successful_run",
      ageMinutes: null,
    };
  }

  const latest = successes[0];
  const ageMs = nowMs - latest.startedMs;
  if (ageMs < -FUTURE_SKEW_MS) {
    return {
      action: "skip",
      reason: "clock_skew_future_timestamp",
      ageMinutes: Number((ageMs / 60000).toFixed(2)),
    };
  }

  const clampedAgeMs = Math.max(0, ageMs);
  const ageMinutes = Number((clampedAgeMs / 60000).toFixed(2));
  if (clampedAgeMs < healAfterMs) {
    return {
      action: "skip",
      reason: "within_heal_threshold",
      ageMinutes,
      latestRunId: latest.run.id ?? null,
    };
  }

  return {
    action: "dispatch",
    reason: "freshness_threshold_exceeded",
    ageMinutes,
    latestRunId: latest.run.id ?? null,
  };
}

async function handleScheduled(env, { fetchImpl = fetch, now = new Date() } = {}) {
  const token = typeof env?.GITHUB_TOKEN === "string" ? env.GITHUB_TOKEN.trim() : "";
  if (!token) {
    return { ok: false, action: "error", reason: "missing_token", status: null };
  }

  const repo = String(env.GITHUB_REPO || "Kitkitkittt/service-status").trim();
  const workflow = String(env.GITHUB_WORKFLOW || "uptime.yml").trim();
  const branch = String(env.GITHUB_REF || "master").trim();
  if (!REPO_PATTERN.test(repo) || !WORKFLOW_PATTERN.test(workflow) || !BRANCH_PATTERN.test(branch) || branch.includes("..")) {
    return { ok: false, action: "error", reason: "invalid_configuration", status: null };
  }

  const apiBase = String(env.GITHUB_API_BASE || "https://api.github.com").replace(/\/+$/, "");
  const headers = {
    Accept: "application/vnd.github+json",
    Authorization: `Bearer ${token}`,
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "service-status-freshness-worker/1",
  };

  const runsUrl = `${apiBase}/repos/${repo}/actions/workflows/${workflow}/runs?branch=${encodeURIComponent(branch)}&per_page=10`;
  let runsResponse;
  try {
    runsResponse = await fetchImpl(runsUrl, {
      method: "GET",
      headers,
      redirect: "error",
      signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
    });
  } catch {
    return { ok: false, action: "error", reason: "runs_fetch_failed", status: null };
  }

  if (!runsResponse.ok) {
    return { ok: false, action: "error", reason: "runs_http_error", status: runsResponse.status };
  }

  let payload;
  try {
    payload = await runsResponse.json();
  } catch {
    return { ok: false, action: "error", reason: "runs_invalid_json", status: runsResponse.status };
  }

  const decision = evaluateWorkerAction(payload?.workflow_runs, now.getTime(), {
    branch,
    healAfterMinutes: env.FRESHNESS_HEAL_AFTER_MINUTES,
    cooldownMinutes: env.COOLDOWN_MINUTES,
  });

  if (decision.action !== "dispatch") {
    return { ok: true, ...decision, status: runsResponse.status };
  }

  // At most one bounded POST; never retry to avoid duplicate triggers.
  const dispatchUrl = `${apiBase}/repos/${repo}/actions/workflows/${workflow}/dispatches`;
  let dispatchResponse;
  try {
    dispatchResponse = await fetchImpl(dispatchUrl, {
      method: "POST",
      headers: { ...headers, "Content-Type": "application/json" },
      body: JSON.stringify({ ref: branch }),
      redirect: "error",
      signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
    });
  } catch {
    return { ok: false, action: "dispatch_failed", reason: "dispatch_transport_error", status: null };
  }

  if (dispatchResponse.status === 204) {
    return { ok: true, action: "dispatched", reason: decision.reason, ageMinutes: decision.ageMinutes, status: 204 };
  }
  return { ok: false, action: "dispatch_failed", reason: "unexpected_dispatch_status", status: dispatchResponse.status };
}

export default {
  async scheduled(_event, env, ctx) {
    ctx.waitUntil(
      handleScheduled(env).then((result) => {
        console.log(JSON.stringify(result));
      }),
    );
  },
};

export { evaluateWorkerAction, handleScheduled };
