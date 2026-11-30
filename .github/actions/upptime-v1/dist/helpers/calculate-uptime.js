"use strict";
var __importDefault = (this && this.__importDefault) || function (mod) {
    return (mod && mod.__esModule) ? mod : { "default": mod };
};
Object.defineProperty(exports, "__esModule", { value: true });
exports.getUptimePercentForSite = void 0;
const dayjs_1 = __importDefault(require("dayjs"));
const fs_extra_1 = require("fs-extra");
const js_yaml_1 = require("js-yaml");
const path_1 = require("path");
const github_1 = require("./github");
const overlap_1 = require("./overlap");
const secrets_1 = require("./secrets");
const mergeOverlappingDowntimeRanges = (ranges) => {
    const sortedRanges = ranges
        .filter(({ start, end }) => end > start)
        .sort((a, b) => a.start - b.start);
    return sortedRanges.reduce((merged, range) => {
        const previousRange = merged[merged.length - 1];
        if (!previousRange || range.start > previousRange.end) {
            merged.push({ ...range });
        }
        else {
            previousRange.end = Math.max(previousRange.end, range.end);
        }
        return merged;
    }, []);
};
/**
 * Get the number of seconds a website has been down
 * @param slug - Slug of the site
 */
const getDowntimeSecondsForSite = async (slug) => {
    const [owner, repo] = (0, secrets_1.getOwnerRepo)();
    const octokit = await (0, github_1.getOctokit)();
    let day = 0;
    let week = 0;
    let month = 0;
    let year = 0;
    let all = 0;
    const dailyMinutesDown = {};
    // Get all the issues for this website
    const { data } = await octokit.issues.listForRepo({
        owner,
        repo,
        labels: `status,${slug}`,
        filter: "all",
        state: "all",
        per_page: 100,
    });
    const now = new Date();
    const downtimeRanges = mergeOverlappingDowntimeRanges(data.map((issue) => ({
        start: new Date(issue.created_at).getTime(),
        end: new Date(issue.closed_at || now).getTime(),
    })));
    // If an incident overlaps another one for the same site, count that
    // downtime only once. Multiple open issues can describe the same outage.
    downtimeRanges.forEach((downtimeRange) => {
        const issueDowntime = downtimeRange.end - downtimeRange.start;
        all += issueDowntime;
        [...Array(365).keys()].forEach((daysAgo) => {
            const date = (0, dayjs_1.default)().subtract(daysAgo, "day");
            const overlap = (0, overlap_1.checkOverlap)(downtimeRange, {
                start: date.startOf("day").toDate().getTime(),
                end: date.endOf("day").toDate().getTime(),
            });
            if (overlap) {
                dailyMinutesDown[date.format("YYYY-MM-DD")] =
                    dailyMinutesDown[date.format("YYYY-MM-DD")] || 0;
                dailyMinutesDown[date.format("YYYY-MM-DD")] += Math.round(overlap / 60000);
            }
        });
        const end = (0, dayjs_1.default)().toDate().getTime();
        day += (0, overlap_1.checkOverlap)(downtimeRange, {
            start: (0, dayjs_1.default)().subtract(1, "day").toDate().getTime(),
            end,
        });
        week += (0, overlap_1.checkOverlap)(downtimeRange, {
            start: (0, dayjs_1.default)().subtract(1, "week").toDate().getTime(),
            end,
        });
        month += (0, overlap_1.checkOverlap)(downtimeRange, {
            start: (0, dayjs_1.default)().subtract(1, "month").toDate().getTime(),
            end,
        });
        year += (0, overlap_1.checkOverlap)(downtimeRange, {
            start: (0, dayjs_1.default)().subtract(1, "year").toDate().getTime(),
            end,
        });
    });
    return {
        day: Math.round(day / 1000),
        week: Math.round(week / 1000),
        month: Math.round(month / 1000),
        year: Math.round(year / 1000),
        all: Math.round(all / 1000),
        dailyMinutesDown,
    };
};
/**
 * Get the uptime percentage for a website
 * @returns Percent string, e.g., 94.43%
 * @param slug - Slug of the site
 */
const getUptimePercentForSite = async (slug) => {
    const site = (0, js_yaml_1.load)((await (0, fs_extra_1.readFile)((0, path_1.join)(".", "history", `${slug}.yml`), "utf8"))
        .split("\n")
        .map((line) => (line.startsWith("- ") ? line.replace("- ", "") : line))
        .join("\n"));
    // Time when we started tracking this website's downtime
    const startDate = new Date(site.startTime || new Date());
    // Number of seconds we have been tracking this website
    const totalSeconds = (new Date().getTime() - startDate.getTime()) / 1000;
    // Number of seconds the site has been down
    const downtimeSeconds = await getDowntimeSecondsForSite(slug);
    const percentage = (downtime, windowSeconds) => {
        // A zero/future start time leaves no positive denominator; treat the site as
        // fully down rather than letting a negative or zero divisor produce >100%.
        const denominator = totalSeconds > 0 ? totalSeconds : 1;
        const boundedWindow = windowSeconds > 0 ? Math.min(windowSeconds, denominator) : denominator;
        const value = 100 - (downtime / boundedWindow) * 100;
        return `${Math.min(100, Math.max(0, value)).toFixed(2)}%`;
    };
    // Return a percentage string. All five values are clamped to [0, 100].
    return {
        day: percentage(downtimeSeconds.day, 86400),
        week: percentage(downtimeSeconds.week, 604800),
        month: percentage(downtimeSeconds.month, 2628288),
        year: percentage(downtimeSeconds.year, 31536000),
        all: percentage(downtimeSeconds.all, 0),
        dailyMinutesDown: downtimeSeconds.dailyMinutesDown,
    };
};
exports.getUptimePercentForSite = getUptimePercentForSite;
//# sourceMappingURL=calculate-uptime.js.map