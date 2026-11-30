import { UpptimeConfig } from "../interfaces";
type SiteConfig = UpptimeConfig["sites"][number];
type HistoryRecord = {
    url?: unknown;
    status?: unknown;
    lastUpdated?: unknown;
    startTime?: unknown;
};
export type ValidatedSummaryRow = {
    slug: string;
    status: "up" | "down" | "degraded";
    uptime: string;
    uptimeDay: string;
    uptimeWeek: string;
    uptimeMonth: string;
    uptimeYear: string;
    time: number;
    timeDay: number;
    timeWeek: number;
    timeMonth: number;
    timeYear: number;
    [key: string]: unknown;
};
export type SummarySnapshot = {
    available: true;
    rows: unknown[];
} | {
    available: false;
};
export type SummarySiteState = {
    eligible: false;
    slug: string;
    reason: "history-absent" | "history-invalid";
} | {
    eligible: true;
    slug: string;
    history: HistoryRecord;
};
export type GraphsSiteState = {
    eligible: false;
    slug: string;
    reason: "history-absent" | "history-invalid" | "summary-absent" | "summary-orphan";
} | {
    eligible: true;
    slug: string;
    history: HistoryRecord;
    summary: ValidatedSummaryRow;
};
/**
 * Upptime's stock history reader strips YAML list prefixes before parsing.
 * Normalizing here keeps the guard compatible with the writer's list form and
 * with older plain-mapping files, without changing either representation.
 */
export declare const normalizeHistorySource: (source: string) => string;
/** Summary gate: verified local history is sufficient for a row. */
export declare const summarySiteState: (site: SiteConfig) => Promise<SummarySiteState>;
/**
 * Read one coherent Summary snapshot for a Graphs run. A missing/non-array
 * summary makes every site ineligible; no per-site reread can observe a row
 * published partway through the run.
 */
export declare const readSummarySnapshot: () => Promise<SummarySnapshot>;
/**
 * Graphs gate: verified history AND the first exact validated matching Summary
 * row in the single snapshot. A malformed/null earlier row is ignored; if no
 * later row validates, the site is ineligible (summary-orphan), with no
 * per-slug output.
 */
export declare const graphsSiteState: (state: SummarySiteState, snapshot: SummarySnapshot) => GraphsSiteState;
export {};
