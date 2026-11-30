"use strict";
Object.defineProperty(exports, "__esModule", { value: true });
const paired_renderer_1 = require("./paired-renderer");
const validRow = {
    slug: "example",
    status: "up",
    uptime: "99.00%",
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
const eligible = {
    eligible: true,
    slug: "example",
    history: { url: "https://example.com", status: "up" },
};
describe("paired renderer summary rows", () => {
    it("ignores malformed/null earlier rows and returns the exact validated row", () => {
        const laterRow = { ...validRow, status: "degraded", time: 412 };
        const result = (0, paired_renderer_1.graphsSiteState)(eligible, {
            available: true,
            rows: [null, { ...validRow, uptime: "bad" }, laterRow],
        });
        expect(result.eligible).toBe(true);
        if (result.eligible)
            expect(result.summary).toBe(laterRow);
    });
    it("returns summary-orphan when no row validates", () => {
        expect((0, paired_renderer_1.graphsSiteState)(eligible, { available: true, rows: [null, { ...validRow, uptime: "bad" }] })).toEqual({ eligible: false, slug: "example", reason: "summary-orphan" });
    });
});
//# sourceMappingURL=paired-renderer.spec.js.map