"use strict";
Object.defineProperty(exports, "__esModule", { value: true });
exports.parseCommitObservation = exports.parseObservation = void 0;
// Upstream writes: "<status prefix> <site name> is <status> (<code> in <time> ms) [skip ci] [upptime]".
// The site name may itself contain a token that looks like observation metadata; the last
// occurrence in the subject line is the actual measurement. Trailers are not considered.
const OBSERVATION = /\((\d+)\s+in\s+(\d+)\s*ms\)/g;
/**
 * Parse the last measurement token in a commit subject. A missing author date is
 * retained as an undated observation for all-time Summary averages; dated plots
 * and windows filter it out later.
 */
const parseObservation = (message) => {
    if (typeof message !== "string")
        return undefined;
    const subject = message.split(/\r?\n/, 1)[0] ?? "";
    let match;
    let last;
    while ((match = OBSERVATION.exec(subject)))
        last = match;
    OBSERVATION.lastIndex = 0;
    if (!last)
        return undefined;
    const responseTime = Number.parseInt(last[2], 10);
    if (!Number.isFinite(responseTime) || responseTime < 0)
        return undefined;
    return { responseTime };
};
exports.parseObservation = parseObservation;
/** Parse a commit into an observation, preserving its author date when usable. */
const parseCommitObservation = (item) => {
    if (!item || typeof item !== "object" || !("commit" in item))
        return undefined;
    const commit = item.commit;
    if (!commit || typeof commit !== "object")
        return undefined;
    const message = "message" in commit ? commit.message : undefined;
    const parsed = (0, exports.parseObservation)(message);
    if (!parsed)
        return undefined;
    const author = "author" in commit ? commit.author : undefined;
    const date = author && typeof author === "object" && "date" in author ? author.date : undefined;
    if (typeof date === "string" && !Number.isNaN(Date.parse(date)))
        return { ...parsed, date };
    return parsed;
};
exports.parseCommitObservation = parseCommitObservation;
//# sourceMappingURL=observation.js.map