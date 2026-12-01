"use strict";
var __importDefault = (this && this.__importDefault) || function (mod) {
    return (mod && mod.__esModule) ? mod : { "default": mod };
};
Object.defineProperty(exports, "__esModule", { value: true });
exports.getResponseTimeForSite = void 0;
const dayjs_1 = __importDefault(require("dayjs"));
const config_1 = require("./config");
const github_1 = require("./github");
const secrets_1 = require("./secrets");
const observation_1 = require("./observation");
/** Calculate the average of some numbers */
const avg = (array) => (array.length ? array.reduce((a, b) => a + b) / array.length : 0);
/** Get commits for a history file */
const getHistoryItems = async (octokit, owner, repo, slug, page) => {
    console.log("Fetching history - page", page);
    const results = await octokit.repos.listCommits({
        owner,
        repo,
        path: `history/${slug}.yml`,
        per_page: 100,
        page,
    });
    let data = results.data;
    if (!data[0])
        return [];
    if (data.length === 100 &&
        !(0, dayjs_1.default)((data[0].commit.author || {}).date).isBefore((0, dayjs_1.default)().subtract(1, "year")))
        data.push(...(await getHistoryItems(octokit, owner, repo, slug, page + 1)));
    return data;
};
const getResponseTimeForSite = async (slug) => {
    const [owner, repo] = (0, secrets_1.getOwnerRepo)();
    const octokit = await (0, github_1.getOctokit)();
    const config = await (0, config_1.getConfig)();
    const data = await getHistoryItems(octokit, owner, repo, slug, 1);
    // Match pinned stock: zero-duration measurements are not samples at all, so
    // they never enter a window or the all-time average. Undated measurements
    // still count toward all-time, but cannot enter a dated window.
    const parsed = data
        .map(observation_1.parseCommitObservation)
        .filter((item) => !!item && item.responseTime !== 0);
    const dated = parsed.filter((item) => typeof item.date === "string");
    const responseTimes = dated.map((item) => [item.date, item.responseTime]);
    const daySum = responseTimes
        .filter((i) => (0, dayjs_1.default)(i[0]).isAfter((0, dayjs_1.default)().subtract(1, "day")))
        .map((i) => i[1]);
    const weekSum = responseTimes
        .filter((i) => (0, dayjs_1.default)(i[0]).isAfter((0, dayjs_1.default)().subtract(1, "week")))
        .map((i) => i[1]);
    const monthSum = responseTimes
        .filter((i) => (0, dayjs_1.default)(i[0]).isAfter((0, dayjs_1.default)().subtract(1, "month")))
        .map((i) => i[1]);
    const yearSum = responseTimes
        .filter((i) => (0, dayjs_1.default)(i[0]).isAfter((0, dayjs_1.default)().subtract(1, "year")))
        .map((i) => i[1]);
    const allSum = parsed.map((item) => item.responseTime);
    console.log("weekSum", weekSum, avg(weekSum));
    // Current status is "up", "down", or "degraded" based on the emoji prefix of the commit message
    const currentStatus = data[0]
        ? data[0].commit.message.split(" ")[0].includes(config.commitPrefixStatusUp || "🟩")
            ? "up"
            : data[0].commit.message.split(" ")[0].includes(config.commitPrefixStatusDegraded || "🟨")
                ? "degraded"
                : "down"
        : "up";
    return {
        day: Math.round(avg(daySum) || 0),
        week: Math.round(avg(weekSum) || 0),
        month: Math.round(avg(monthSum) || 0),
        year: Math.round(avg(yearSum) || 0),
        all: Math.round(avg(allSum) || 0),
        currentStatus,
    };
};
exports.getResponseTimeForSite = getResponseTimeForSite;
//# sourceMappingURL=calculate-response-time.js.map