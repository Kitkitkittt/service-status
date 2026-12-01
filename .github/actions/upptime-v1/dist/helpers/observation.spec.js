"use strict";
Object.defineProperty(exports, "__esModule", { value: true });
const observation_1 = require("./observation");
const commit = (message, date) => ({
    commit: { message, author: date === undefined ? undefined : { date } },
});
describe("observation metadata", () => {
    it("preserves Signing in is up (200 in 412 ms) as 412", () => {
        expect((0, observation_1.parseCommitObservation)(commit("🟩 Signing in is up (200 in 412 ms) [skip ci] [upptime]", "2026-11-30T11:55:00.000Z"))).toEqual({ date: "2026-11-30T11:55:00.000Z", responseTime: 412 });
    });
    it("parses the final measurement token regardless of the site name", () => {
        expect((0, observation_1.parseCommitObservation)(commit("🟩 Signing in is up (200 in 999 ms) [skip ci]", "2026-11-30T11:55:00.000Z"))).toEqual({ date: "2026-11-30T11:55:00.000Z", responseTime: 999 });
        expect((0, observation_1.parseObservation)("🟩 Name (200 in 999 ms) is up (200 in 412 ms) [skip ci]"))
            .toEqual({ responseTime: 412 });
        expect((0, observation_1.parseObservation)("🟩 Café is up (200 in 337 ms)")).toEqual({ responseTime: 337 });
    });
    it("retains zero and undated measurements for all-time Summary", () => {
        expect((0, observation_1.parseCommitObservation)(commit("🟩 Site is up (200 in 0 ms)", "2026-11-30T11:55:00Z")))
            .toEqual({ date: "2026-11-30T11:55:00Z", responseTime: 0 });
        expect((0, observation_1.parseCommitObservation)(commit("🟩 Site is up (200 in 412 ms)")))
            .toEqual({ responseTime: 412 });
    });
    it("rejects absent or malformed metadata", () => {
        expect((0, observation_1.parseObservation)("🟩 Signing in is up")).toBeUndefined();
        expect((0, observation_1.parseObservation)("🟩 Site is up (200 in x ms)")).toBeUndefined();
        expect((0, observation_1.parseCommitObservation)({ commit: { message: "🟩 Site is up (200 in 412 ms)" } }))
            .toEqual({ responseTime: 412 });
        expect((0, observation_1.parseCommitObservation)(null)).toBeUndefined();
    });
});
//# sourceMappingURL=observation.spec.js.map