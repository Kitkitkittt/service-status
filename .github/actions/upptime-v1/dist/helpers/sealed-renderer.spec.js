"use strict";
Object.defineProperty(exports, "__esModule", { value: true });
const fs_1 = require("fs");
const os_1 = require("os");
const path_1 = require("path");
jest.mock("./github", () => ({ getOctokit: jest.fn() }));
jest.mock("./secrets", () => ({ getOwnerRepo: jest.fn() }));
const loadHelpers = () => {
    jest.resetModules();
    const { getOctokit } = require("./github");
    const { getOwnerRepo } = require("./secrets");
    const { getUptimePercentForSite } = require("./calculate-uptime");
    const { getResponseTimeForSite } = require("./calculate-response-time");
    return { getOctokit, getOwnerRepo, getUptimePercentForSite, getResponseTimeForSite };
};
describe("sealed renderer numeric bounds and zero mixture", () => {
    const originalCwd = process.cwd();
    let cwd = "";
    beforeEach(() => {
        jest.useFakeTimers().setSystemTime(new Date("2026-11-30T12:00:00Z"));
        cwd = (0, fs_1.mkdtempSync)((0, path_1.join)((0, os_1.tmpdir)(), "sealed-renderer-numeric-"));
        (0, fs_1.mkdirSync)((0, path_1.join)(cwd, "history"));
        (0, fs_1.writeFileSync)((0, path_1.join)(cwd, ".upptimerc.yml"), "owner: owner\nrepo: repo\nsites: []\n");
        (0, fs_1.writeFileSync)((0, path_1.join)(cwd, "history", "example.yml"), [
            "url: https://example.com",
            "status: up",
            "code: 200",
            "responseTime: 0",
            "lastUpdated: 2026-11-30T12:00:00Z",
            "startTime: 2026-11-30T11:00:00Z",
            "generator: Upptime <https://github.com/upptime/upptime>",
        ].join("\n"));
        process.chdir(cwd);
    });
    afterEach(() => {
        process.chdir(originalCwd);
        (0, fs_1.rmSync)(cwd, { recursive: true, force: true });
        jest.useRealTimers();
        jest.clearAllMocks();
    });
    it("keeps all five uptime percentages inside [0,100] for an impossible outage", async () => {
        const { getOctokit, getOwnerRepo, getUptimePercentForSite } = loadHelpers();
        getOwnerRepo.mockReturnValue(["owner", "repo"]);
        getOctokit.mockResolvedValue({
            issues: {
                listForRepo: jest.fn().mockResolvedValue({
                    data: [
                        {
                            created_at: "2026-11-01T00:00:00Z",
                            closed_at: "2026-11-29T00:00:00Z",
                        },
                    ],
                }),
            },
        });
        const result = await getUptimePercentForSite("example");
        const values = [result.day, result.week, result.month, result.year, result.all];
        expect(values).toHaveLength(5);
        for (const value of values) {
            const parsed = Number.parseFloat(value);
            expect(Number.isFinite(parsed)).toBe(true);
            expect(parsed).toBeGreaterThanOrEqual(0);
            expect(parsed).toBeLessThanOrEqual(100);
        }
    });
    it("retains zero/undated samples for all-time but excludes them from dated windows", async () => {
        const { getOctokit, getOwnerRepo, getResponseTimeForSite } = loadHelpers();
        getOwnerRepo.mockReturnValue(["owner", "repo"]);
        getOctokit.mockResolvedValue({
            repos: {
                listCommits: jest.fn().mockResolvedValue({
                    data: [
                        { commit: { message: "🟩 Example is up (200 in 0 ms)", author: { date: "2026-11-30T11:59:00Z" } } },
                        { commit: { message: "🟩 Example is up (200 in 400 ms)", author: { date: "2026-11-30T11:58:00Z" } } },
                        { commit: { message: "🟩 Example is up (200 in 800 ms)" } },
                    ],
                }),
            },
        });
        const result = await getResponseTimeForSite("example");
        expect(result.day).toBe(400);
        expect(result.week).toBe(400);
        expect(result.month).toBe(400);
        expect(result.year).toBe(400);
        // Zero is excluded; the undated 800 ms sample still counts all-time.
        expect(result.all).toBe(600);
    });
});
//# sourceMappingURL=sealed-renderer.spec.js.map