import { Octokit } from "@octokit/rest";
import { ChartJSNodeCanvas } from "chartjs-node-canvas";
type HistoryCommit = {
    commit: {
        message: unknown;
        author?: {
            date?: unknown;
        };
    };
};
type RenderOptions = Parameters<ChartJSNodeCanvas["renderToBuffer"]>[0];
/** Get commits for a history file. */
export declare const getHistoryItems: (octokit: Octokit, owner: string, repo: string, slug: string, page: number) => Promise<HistoryCommit[]>;
export declare const generateGraphs: (options?: {
    renderToBuffer?: (chart: RenderOptions) => Promise<Buffer>;
}) => Promise<void>;
export {};
