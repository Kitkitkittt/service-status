"use strict";
Object.defineProperty(exports, "__esModule", { value: true });
jest.mock("fs-extra", () => ({
    mkdirp: jest.fn().mockResolvedValue(undefined),
    readFile: jest.fn().mockResolvedValue("sites: []\n"),
    remove: jest.fn().mockResolvedValue(undefined),
}));
jest.mock("js-yaml", () => ({ load: jest.fn().mockReturnValue({ commitMessages: {} }) }));
jest.mock("./helpers/init-check", () => ({ shouldContinue: jest.fn().mockResolvedValue(true) }));
jest.mock("./helpers/temp", () => ({ tempFixes: jest.fn().mockResolvedValue(undefined) }));
jest.mock("./helpers/git", () => ({ commit: jest.fn(), push: jest.fn() }));
jest.mock("./upptime-graphs/source", () => ({ generateGraphs: jest.fn() }));
jest.mock("@actions/core", () => ({
    debug: jest.fn(),
    getInput: jest.fn(),
    setFailed: jest.fn(),
}));
jest.mock("./helpers/secrets", () => ({
    getSecret: jest.fn().mockReturnValue("test-token"),
    hydrateSecretsEnvironment: jest.fn(),
}));
jest.mock("./helpers/workflows", () => ({ getUptimeMonitorVersion: jest.fn().mockResolvedValue("test") }));
jest.mock("./summary", () => ({ generateSummary: jest.fn() }));
jest.mock("./site", () => ({ generateSite: jest.fn() }));
jest.mock("./update", () => ({ update: jest.fn() }));
jest.mock("./update-template", () => ({ updateTemplate: jest.fn() }));
jest.mock("./dependencies", () => ({ updateDependencies: jest.fn() }));
const core_1 = require("@actions/core");
const crypto_1 = require("crypto");
const child_process_1 = require("child_process");
const fs_1 = require("fs");
const os_1 = require("os");
const path_1 = require("path");
const graphs_1 = require("./graphs");
const index_1 = require("./index");
const update_template_1 = require("./update-template");
const guardedRenderer = require("./upptime-graphs/source").generateGraphs;
describe("production graphs publication", () => {
    const originalCwd = process.cwd();
    let fixtures;
    const createRemoteRepo = () => {
        const root = (0, fs_1.mkdtempSync)((0, path_1.join)((0, os_1.tmpdir)(), `graphs-publish-${(0, crypto_1.randomUUID)()}-`));
        fixtures.push(root);
        const remote = (0, path_1.join)(root, "remote.git");
        const work = (0, path_1.join)(root, "work");
        const git = (args, cwd = root) => (0, child_process_1.execFileSync)("git", args, { cwd, encoding: "utf8", stdio: "pipe" });
        (0, child_process_1.execFileSync)("git", ["init", "--bare", remote], { stdio: "pipe" });
        (0, child_process_1.execFileSync)("git", ["init", work], { stdio: "pipe" });
        git(["remote", "add", "origin", remote], work);
        git(["config", "user.email", "seed@example.com"], work);
        git(["config", "user.name", "Seed"], work);
        git(["commit", "--allow-empty", "-m", "seed"], work);
        git(["push", "-u", "origin", "HEAD"], work);
        process.chdir(work);
        return { root, remote, work, git };
    };
    beforeEach(() => {
        jest.clearAllMocks();
        fixtures = [];
        core_1.getInput.mockReturnValue("update");
        jest.spyOn(console, "log").mockImplementation(() => { });
    });
    afterEach(() => {
        process.chdir(originalCwd);
        console.log.mockRestore();
        for (const fixture of fixtures)
            (0, fs_1.rmSync)(fixture, { recursive: true, force: true });
    });
    it("calls the guarded renderer in-process before commit and push", async () => {
        createRemoteRepo();
        const { commit, push } = require("./helpers/git");
        const { remove } = require("fs-extra");
        const order = [];
        guardedRenderer.mockImplementationOnce(async () => {
            order.push("renderer");
        });
        commit.mockImplementationOnce(() => {
            order.push("commit");
        });
        push.mockImplementationOnce(() => {
            order.push("push");
        });
        await (0, graphs_1.generateGraphs)();
        expect(order).toEqual(["renderer", "commit", "push"]);
        expect(commit).toHaveBeenCalledWith(":bento: Update graphs [skip ci]", undefined, undefined, undefined);
        expect(push).toHaveBeenCalledTimes(1);
        expect(remove).toHaveBeenCalledTimes(5);
    });
    it("propagates a rejected push as a nonzero-equivalent failure", async () => {
        const { root, remote, work, git } = createRemoteRepo();
        // Local commit that the remote has not seen.
        (0, fs_1.mkdirSync)((0, path_1.join)(work, "graphs"));
        (0, fs_1.writeFileSync)((0, path_1.join)(work, "graphs", "local.txt"), "local\n");
        git(["add", "."], work);
        git(["commit", "-m", "local graphs"], work);
        // Advance the remote from a second clone so the local push cannot fast-forward.
        const other = (0, path_1.join)(root, "other");
        (0, child_process_1.execFileSync)("git", ["clone", remote, other], { stdio: "pipe" });
        git(["config", "user.email", "other@example.com"], other);
        git(["config", "user.name", "Other"], other);
        git(["commit", "--allow-empty", "-m", "remote advance"], other);
        git(["push"], other);
        const bareHead = (0, child_process_1.execFileSync)("git", ["--git-dir", remote, "rev-parse", "HEAD"], {
            encoding: "utf8",
        }).trim();
        guardedRenderer.mockResolvedValueOnce(undefined);
        const actualPush = jest.requireActual("./helpers/git").push;
        (require("./helpers/git")).push.mockImplementationOnce(() => actualPush());
        await expect((0, graphs_1.generateGraphs)()).rejects.toThrow(/git push failed|rejected|non-fast-forward/i);
        expect((0, child_process_1.execFileSync)("git", ["--git-dir", remote, "rev-parse", "HEAD"], { encoding: "utf8" }).trim()).toBe(bareHead);
    });
});
describe("explicit command allowlist", () => {
    beforeEach(() => jest.clearAllMocks());
    it("rejects unknown and update-template before generation, probing, writing, or pushing", async () => {
        const { generateSummary } = require("./summary");
        const { generateSite } = require("./site");
        const { update } = require("./update");
        const { generateGraphs: guardedGraphs } = require("./upptime-graphs/source");
        const { push } = require("./helpers/git");
        for (const command of ["update-template", "update-dependencies", "bogus", ""]) {
            await expect((0, index_1.dispatch)(command)).rejects.toThrow(/Unknown command/);
        }
        expect(update_template_1.updateTemplate).not.toHaveBeenCalled();
        expect(generateSummary).not.toHaveBeenCalled();
        expect(generateSite).not.toHaveBeenCalled();
        expect(update).not.toHaveBeenCalled();
        expect(guardedGraphs).not.toHaveBeenCalled();
        expect(push).not.toHaveBeenCalled();
    });
});
//# sourceMappingURL=graphs.spec.js.map