"use strict";
Object.defineProperty(exports, "__esModule", { value: true });
exports.parseCommand = exports.ALLOWED_COMMANDS = void 0;
/** Guard command names accepted by the action entrypoint. */
exports.ALLOWED_COMMANDS = [
    "update",
    "response-time",
    "readme",
    "graphs",
    "site",
];
const isAllowedCommand = (value) => exports.ALLOWED_COMMANDS.includes(value);
/** Shared allowlist used before any probe, render, write, or push. */
const parseCommand = (value) => {
    if (!value || !isAllowedCommand(value)) {
        throw new Error(`Unknown command: ${value ?? "(empty)"}`);
    }
    return value;
};
exports.parseCommand = parseCommand;
//# sourceMappingURL=command.js.map