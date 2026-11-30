/** Guard command names accepted by the action entrypoint. */
export declare const ALLOWED_COMMANDS: readonly ["update", "response-time", "readme", "graphs", "site"];
export type AllowedCommand = (typeof ALLOWED_COMMANDS)[number];
/** Shared allowlist used before any probe, render, write, or push. */
export declare const parseCommand: (value: string | undefined) => AllowedCommand;
