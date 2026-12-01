"use strict";
Object.defineProperty(exports, "__esModule", { value: true });
exports.graphsSiteState = exports.readSummarySnapshot = exports.summarySiteState = exports.normalizeHistorySource = void 0;
const fs_extra_1 = require("fs-extra");
const js_yaml_1 = require("js-yaml");
const path_1 = require("path");
const slug_1 = require("../helpers/slug");
const STATUS = ["up", "down", "degraded"];
const UPTIME = /^\d+\.\d{2}%$/;
const finiteNumber = (value) => typeof value === "number" && Number.isFinite(value) && value >= 0;
const validDate = (value) => typeof value === "string" && !Number.isNaN(Date.parse(value));
/**
 * Upptime's stock history reader strips YAML list prefixes before parsing.
 * Normalizing here keeps the guard compatible with the writer's list form and
 * with older plain-mapping files, without changing either representation.
 */
const normalizeHistorySource = (source) => source
    .split("\n")
    .map((line) => (line.startsWith("- ") ? line.replace("- ", "") : line))
    .join("\n");
exports.normalizeHistorySource = normalizeHistorySource;
const validHistory = (value, url) => {
    if (!value || typeof value !== "object" || Array.isArray(value))
        return false;
    const record = value;
    if (record.url !== url)
        return false;
    if (typeof record.status !== "string" || !STATUS.includes(record.status))
        return false;
    if (record.lastUpdated !== undefined && !validDate(record.lastUpdated))
        return false;
    if (record.startTime !== undefined && !validDate(record.startTime))
        return false;
    return true;
};
/** A row is usable only when every value Graphs renders is present and well formed. */
const validatedRow = (value, slug) => {
    if (!value || typeof value !== "object" || Array.isArray(value))
        return undefined;
    const row = value;
    if (row.slug !== slug)
        return undefined;
    if (typeof row.status !== "string" || !STATUS.includes(row.status))
        return undefined;
    if (typeof row.uptime !== "string" || !UPTIME.test(row.uptime))
        return undefined;
    for (const key of ["uptimeDay", "uptimeWeek", "uptimeMonth", "uptimeYear"]) {
        if (typeof row[key] !== "string" || !UPTIME.test(row[key]))
            return undefined;
    }
    for (const key of ["time", "timeDay", "timeWeek", "timeMonth", "timeYear"]) {
        if (!finiteNumber(row[key]))
            return undefined;
    }
    return row;
};
const readHistory = async (slug) => {
    try {
        return (0, js_yaml_1.load)((0, exports.normalizeHistorySource)(await (0, fs_extra_1.readFile)((0, path_1.join)(".", "history", `${slug}.yml`), "utf8")));
    }
    catch {
        return { error: "history-absent" };
    }
};
/** Summary gate: verified local history is sufficient for a row. */
const summarySiteState = async (site) => {
    const slug = (0, slug_1.getSiteSlug)(site);
    const history = await readHistory(slug);
    if (history && typeof history === "object" && "error" in history)
        return { eligible: false, slug, reason: "history-absent" };
    if (!validHistory(history, site.url))
        return { eligible: false, slug, reason: "history-invalid" };
    return { eligible: true, slug, history };
};
exports.summarySiteState = summarySiteState;
/**
 * Read one coherent Summary snapshot for a Graphs run. A missing/non-array
 * summary makes every site ineligible; no per-site reread can observe a row
 * published partway through the run.
 */
const readSummarySnapshot = async () => {
    try {
        const rows = JSON.parse(await (0, fs_extra_1.readFile)((0, path_1.join)(".", "history", "summary.json"), "utf8"));
        return Array.isArray(rows) ? { available: true, rows } : { available: false };
    }
    catch {
        return { available: false };
    }
};
exports.readSummarySnapshot = readSummarySnapshot;
/**
 * Graphs gate: verified history AND the first exact validated matching Summary
 * row in the single snapshot. A malformed/null earlier row is ignored; if no
 * later row validates, the site is ineligible (summary-orphan), with no
 * per-slug output.
 */
const graphsSiteState = (state, snapshot) => {
    if (!state.eligible)
        return state;
    if (!snapshot.available)
        return { eligible: false, slug: state.slug, reason: "summary-absent" };
    for (const row of snapshot.rows) {
        const validated = validatedRow(row, state.slug);
        if (validated)
            return {
                eligible: true,
                slug: state.slug,
                history: state.history,
                summary: validated,
            };
    }
    return { eligible: false, slug: state.slug, reason: "summary-orphan" };
};
exports.graphsSiteState = graphsSiteState;
//# sourceMappingURL=paired-renderer.js.map