"use strict";
var __importDefault = (this && this.__importDefault) || function (mod) {
    return (mod && mod.__esModule) ? mod : { "default": mod };
};
Object.defineProperty(exports, "__esModule", { value: true });
exports.generateGraphs = exports.getHistoryItems = void 0;
const chartjs_node_canvas_1 = require("chartjs-node-canvas");
const dayjs_1 = __importDefault(require("dayjs"));
const fs_extra_1 = require("fs-extra");
const js_yaml_1 = require("js-yaml");
const path_1 = require("path");
const github_1 = require("../../helpers/github");
const paired_renderer_1 = require("../../guards/paired-renderer");
const observation_1 = require("../../helpers/observation");
let canvasRenderService;
/** Construct the native renderer only when an eligible site needs it. */
const getRenderService = () => {
    canvasRenderService ??= new chartjs_node_canvas_1.ChartJSNodeCanvas({ width: 600, height: 400 });
    return canvasRenderService;
};
/** Get commits for a history file. */
const getHistoryItems = async (octokit, owner, repo, slug, page) => {
    console.log("Fetching history - page", page);
    const results = await octokit.repos.listCommits({
        owner,
        repo,
        path: `history/${slug}.yml`,
        per_page: 100,
        page,
    });
    const data = (results.data || []);
    if (data.length !== 100)
        return data;
    // Pinned stock keeps paging unless the first commit is provably older than a
    // year. An absent or unparseable date is not proof, so it continues paging
    // rather than truncating the history at the first full page.
    const firstDate = data[0]?.commit?.author?.date;
    if (typeof firstDate === "string" &&
        !Number.isNaN(Date.parse(firstDate)) &&
        (0, dayjs_1.default)(firstDate).isBefore((0, dayjs_1.default)().subtract(1, "year")))
        return data;
    data.push(...(await (0, exports.getHistoryItems)(octokit, owner, repo, slug, page + 1)));
    return data;
};
exports.getHistoryItems = getHistoryItems;
const getUptimeColor = (uptime) => uptime > 95
    ? "brightgreen"
    : uptime > 90
        ? "green"
        : uptime > 85
            ? "yellowgreen"
            : uptime > 80
                ? "yellow"
                : uptime > 75
                    ? "orange"
                    : "red";
const getResponseTimeColor = (responseTime) => responseTime === 0
    ? "red"
    : responseTime < 200
        ? "brightgreen"
        : responseTime < 400
            ? "green"
            : responseTime < 600
                ? "yellowgreen"
                : responseTime < 800
                    ? "yellow"
                    : responseTime < 1000
                        ? "orange"
                        : "red";
const clampPercent = (value) => Math.min(100, Math.max(0, value));
const generateGraphs = async (options = {}) => {
    const config = (0, js_yaml_1.load)(await (0, fs_extra_1.readFile)((0, path_1.join)(".", ".upptimerc.yml"), "utf8"));
    const owner = config.owner;
    const repo = config.repo;
    // Shared host GitHub configuration/client semantics: honors configured
    // user-agent, PAT, and secret environment from the Summary helper.
    const octokit = await (0, github_1.getOctokit)();
    await (0, fs_extra_1.ensureDir)((0, path_1.join)(".", "graphs"));
    const summarySnapshot = await (0, paired_renderer_1.readSummarySnapshot)();
    const eligibleStates = [];
    for await (const site of config.sites) {
        const state = await (0, paired_renderer_1.summarySiteState)(site);
        const guarded = (0, paired_renderer_1.graphsSiteState)(state, summarySnapshot);
        if (!guarded.eligible) {
            console.log(`Skipping Graphs output for ${guarded.slug}: ${guarded.reason}`);
            continue;
        }
        eligibleStates.push(state);
    }
    const renderToBuffer = options.renderToBuffer ?? ((chart) => getRenderService().renderToBuffer(chart));
    const writeChart = async (path, labels, values) => {
        await (0, fs_extra_1.ensureFile)((0, path_1.join)(".", "graphs", path));
        await (0, fs_extra_1.writeFile)((0, path_1.join)(".", "graphs", path), await renderToBuffer({
            type: "line",
            data: {
                labels: [1, ...labels],
                datasets: [
                    {
                        backgroundColor: "#89e0cf",
                        borderColor: "#1abc9c",
                        data: [1, ...values],
                    },
                ],
            },
            options: {
                elements: { point: { radius: 0, hoverRadius: 0, hitRadius: 0 } },
                legend: { display: false },
                scales: {
                    xAxes: [{ display: false, gridLines: { display: false } }],
                    yAxes: [{ display: false, gridLines: { display: false } }],
                },
            },
        }));
    };
    for await (const state of eligibleStates) {
        const guarded = (0, paired_renderer_1.graphsSiteState)(state, summarySnapshot);
        if (!guarded.eligible)
            continue;
        const slug = guarded.slug;
        const item = guarded.summary;
        const uptime = clampPercent(parseFloat(item.uptime));
        const uptimeDay = clampPercent(parseFloat(item.uptimeDay));
        const uptimeWeek = clampPercent(parseFloat(item.uptimeWeek));
        const uptimeMonth = clampPercent(parseFloat(item.uptimeMonth));
        const uptimeYear = clampPercent(parseFloat(item.uptimeYear));
        const responseTime = item.time;
        const timeDay = item.timeDay;
        const timeWeek = item.timeWeek;
        const timeMonth = item.timeMonth;
        const timeYear = item.timeYear;
        await (0, fs_extra_1.ensureDir)((0, path_1.join)(".", "api", slug));
        await (0, fs_extra_1.writeJson)((0, path_1.join)(".", "api", slug, "uptime.json"), {
            schemaVersion: 1,
            label: "uptime",
            message: `${uptime}%`,
            color: getUptimeColor(uptime),
        });
        await (0, fs_extra_1.writeJson)((0, path_1.join)(".", "api", slug, "uptime-day.json"), {
            schemaVersion: 1,
            label: "uptime 24h",
            message: `${uptimeDay}%`,
            color: getUptimeColor(uptimeDay),
        });
        await (0, fs_extra_1.writeJson)((0, path_1.join)(".", "api", slug, "uptime-week.json"), {
            schemaVersion: 1,
            label: "uptime 7d",
            message: `${uptimeWeek}%`,
            color: getUptimeColor(uptimeWeek),
        });
        await (0, fs_extra_1.writeJson)((0, path_1.join)(".", "api", slug, "uptime-month.json"), {
            schemaVersion: 1,
            label: "uptime 30d",
            message: `${uptimeMonth}%`,
            color: getUptimeColor(uptimeMonth),
        });
        await (0, fs_extra_1.writeJson)((0, path_1.join)(".", "api", slug, "uptime-year.json"), {
            schemaVersion: 1,
            label: "uptime 1y",
            message: `${uptimeYear}%`,
            color: getUptimeColor(uptimeYear),
        });
        await (0, fs_extra_1.writeJson)((0, path_1.join)(".", "api", slug, "response-time.json"), {
            schemaVersion: 1,
            label: "response time",
            message: `${responseTime} ms`,
            color: getResponseTimeColor(responseTime),
        });
        await (0, fs_extra_1.writeJson)((0, path_1.join)(".", "api", slug, "response-time-day.json"), {
            schemaVersion: 1,
            label: "response time 24h",
            message: `${timeDay} ms`,
            color: getResponseTimeColor(timeDay),
        });
        await (0, fs_extra_1.writeJson)((0, path_1.join)(".", "api", slug, "response-time-week.json"), {
            schemaVersion: 1,
            label: "response time 7d",
            message: `${timeWeek} ms`,
            color: getResponseTimeColor(timeWeek),
        });
        await (0, fs_extra_1.writeJson)((0, path_1.join)(".", "api", slug, "response-time-month.json"), {
            schemaVersion: 1,
            label: "response time 30d",
            message: `${timeMonth} ms`,
            color: getResponseTimeColor(timeMonth),
        });
        await (0, fs_extra_1.writeJson)((0, path_1.join)(".", "api", slug, "response-time-year.json"), {
            schemaVersion: 1,
            label: "response time 1y",
            message: `${timeYear} ms`,
            color: getResponseTimeColor(timeYear),
        });
        const items = await (0, exports.getHistoryItems)(octokit, owner, repo, slug, 1);
        // Match pinned stock: zero-duration samples are excluded from all plots,
        // and only observations with a usable date may enter dated windows.
        const responseTimes = items
            .map(observation_1.parseCommitObservation)
            .filter((item) => !!item &&
            typeof item.date === "string" &&
            item.responseTime !== 0 &&
            Number.isFinite(item.responseTime))
            .map((item) => ({ date: item.date, responseTime: item.responseTime }));
        const now = (0, dayjs_1.default)();
        const within = (date, amount, unit) => (0, dayjs_1.default)(date).isAfter(now.subtract(amount, unit));
        const dataItems = [
            [`${slug}/response-time-day.png`, responseTimes.filter((i) => within(i.date, 1, "day"))],
            [`${slug}/response-time-week.png`, responseTimes.filter((i) => within(i.date, 1, "week"))],
            [`${slug}/response-time-month.png`, responseTimes.filter((i) => within(i.date, 1, "month"))],
            [`${slug}/response-time-year.png`, responseTimes.filter((i) => within(i.date, 1, "year"))],
        ];
        for await (const [path, samples] of dataItems) {
            await writeChart(path, samples.map((item) => item.date).reverse(), samples.map((item) => item.responseTime).reverse());
        }
        await writeChart(`${slug}/response-time.png`, responseTimes.map((item) => item.date).reverse(), responseTimes.map((item) => item.responseTime).reverse());
    }
};
exports.generateGraphs = generateGraphs;
//# sourceMappingURL=index.js.map