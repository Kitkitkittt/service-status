"use strict";
Object.defineProperty(exports, "__esModule", { value: true });
const renderSpy = jest.fn().mockResolvedValue(Buffer.from("png"));
jest.mock("chartjs-node-canvas", () => ({
    ChartJSNodeCanvas: jest.fn().mockImplementation(() => ({
        renderToBuffer: renderSpy,
    })),
}));
jest.mock("@octokit/rest", () => ({
    Octokit: jest.fn().mockImplementation(() => ({ repos: { listCommits: jest.fn() } })),
}));
jest.mock("@sindresorhus/slugify", () => ({
    __esModule: true,
    default: jest.fn((value) => value.toLowerCase().replace(/\s+/g, "-")),
}));
jest.mock("../../helpers/github", () => ({ getOctokit: jest.fn() }));
jest.mock("../../guards/paired-renderer", () => ({
    summarySiteState: jest.fn(),
    graphsSiteState: jest.fn(),
    readSummarySnapshot: jest.fn(),
}));
const chartjs_node_canvas_1 = require("chartjs-node-canvas");
const crypto_1 = require("crypto");
const fs_1 = require("fs");
const fs_2 = require("fs");
const os_1 = require("os");
const path_1 = require("path");
const github_1 = require("../../helpers/github");
const paired_renderer_1 = require("../../guards/paired-renderer");
const index_1 = require("./index");
const historyCommit = (message, date) => ({
    commit: { message, author: date === undefined ? undefined : { date } },
});
const site = { name: "Example", url: "https://example.com" };
const summaryRow = {
    slug: "example",
    status: "up",
    uptime: "100.00%",
    uptimeDay: "100.00%",
    uptimeWeek: "100.00%",
    uptimeMonth: "100.00%",
    uptimeYear: "100.00%",
    time: 200,
    timeDay: 200,
    timeWeek: 200,
    timeMonth: 200,
    timeYear: 200,
};
describe("guarded graphs renderer", () => {
    const originalCwd = process.cwd();
    let cwd = "";
    let listCommits;
    let fixtures = [];
    beforeEach(() => {
        jest.resetModules();
        jest.clearAllMocks();
        renderSpy.mockClear();
        fixtures = [];
        cwd = (0, fs_1.mkdtempSync)((0, path_1.join)((0, os_1.tmpdir)(), `graphs-render-${(0, crypto_1.randomUUID)()}-`));
        fixtures.push(cwd);
        (0, fs_2.mkdirSync)((0, path_1.join)(cwd, ".git"));
        (0, fs_1.writeFileSync)((0, path_1.join)(cwd, ".upptimerc.yml"), "owner: owner\nrepo: repo\nsites: []\n");
        process.chdir(cwd);
        listCommits = jest.fn();
        github_1.getOctokit.mockResolvedValue({ repos: { listCommits } });
    });
    afterEach(() => {
        process.chdir(originalCwd);
        fixtures.forEach((fixture) => (0, fs_1.rmSync)(fixture, { recursive: true, force: true }));
    });
    it("does not construct canvas when no eligible site exists", async () => {
        paired_renderer_1.readSummarySnapshot.mockResolvedValue({ available: false });
        paired_renderer_1.summarySiteState.mockResolvedValue({
            eligible: false,
            slug: "example",
            reason: "summary-absent",
        });
        paired_renderer_1.graphsSiteState.mockImplementation((state) => state);
        await (0, index_1.generateGraphs)();
        expect(chartjs_node_canvas_1.ChartJSNodeCanvas).not.toHaveBeenCalled();
        expect(renderSpy).not.toHaveBeenCalled();
    });
    it("clamps uptime values and excludes zero-duration samples from every plot", async () => {
        (0, fs_1.writeFileSync)((0, path_1.join)(cwd, ".upptimerc.yml"), "owner: owner\nrepo: repo\nsites:\n  - name: Example\n    url: https://example.com\n");
        paired_renderer_1.readSummarySnapshot.mockResolvedValue({
            available: true,
            rows: [{ ...summaryRow, uptime: "101.00%", uptimeDay: "-1.00%" }],
        });
        paired_renderer_1.summarySiteState.mockResolvedValue({
            eligible: true,
            slug: "example",
            history: {},
        });
        paired_renderer_1.graphsSiteState.mockImplementation((state) => ({
            ...state,
            eligible: true,
            summary: {
                slug: "example",
                status: "up",
                uptime: "101.00%",
                uptimeDay: "-1.00%",
                uptimeWeek: "100.00%",
                uptimeMonth: "100.00%",
                uptimeYear: "100.00%",
                time: 200,
                timeDay: 200,
                timeWeek: 200,
                timeMonth: 200,
                timeYear: 200,
            },
        }));
        listCommits.mockResolvedValue({
            data: [
                historyCommit("🟩 Example is up (200 in 0 ms)", "2026-11-30T11:59:00Z"),
                historyCommit("🟩 Example is up (200 in 412 ms)", "2026-11-30T11:58:00Z"),
                historyCommit("🟩 Example is up (200 in 999 ms)"),
                historyCommit("🟩 Example is up (200 in 500 ms)", "2026-11-30T11:57:00Z"),
            ],
        });
        jest.useFakeTimers().setSystemTime(new Date("2026-11-30T12:00:00Z"));
        try {
            await (0, index_1.generateGraphs)();
        }
        finally {
            jest.useRealTimers();
        }
        expect(JSON.parse((0, fs_1.readFileSync)((0, path_1.join)(cwd, "api", "example", "uptime.json"), "utf8"))).toEqual({
            schemaVersion: 1,
            label: "uptime",
            message: "100%",
            color: "brightgreen",
        });
        expect(JSON.parse((0, fs_1.readFileSync)((0, path_1.join)(cwd, "api", "example", "uptime-day.json"), "utf8")).message).toBe("0%");
        expect(renderSpy).toHaveBeenCalledTimes(5);
        // Zero and undated samples are excluded from every plot (pinned stock).
        for (const chart of renderSpy.mock.calls) {
            const data = chart[0].data;
            expect(data.datasets[0].data).not.toContain(0);
            expect(data.labels).not.toContain("2026-11-30T11:59:00Z");
            expect(data.labels.every((label) => label === 1 || typeof label === "string")).toBe(true);
        }
        const allTime = renderSpy.mock.calls[4][0].data;
        expect(allTime.labels).toContain("2026-11-30T11:57:00Z");
        // Dated windows depend on a real author date; the undated 999 ms sample is excluded everywhere.
        for (const chart of renderSpy.mock.calls) {
            const data = chart[0].data;
            expect(data.datasets[0].data).not.toContain(999);
        }
        expect(chartjs_node_canvas_1.ChartJSNodeCanvas).toHaveBeenCalledTimes(1);
    });
    it("continues pagination when the first history item has no usable date", async () => {
        const firstPage = Array.from({ length: 100 }, () => historyCommit("🟩 Example is up (200 in 1 ms)"));
        listCommits.mockResolvedValueOnce({ data: firstPage }).mockResolvedValueOnce({ data: [] });
        const items = await (0, index_1.getHistoryItems)({ repos: { listCommits } }, "owner", "repo", "example", 1);
        expect(listCommits).toHaveBeenCalledTimes(2);
        expect(items).toHaveLength(100);
    });
});
//# sourceMappingURL=index.spec.js.map