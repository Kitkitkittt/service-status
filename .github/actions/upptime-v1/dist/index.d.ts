/** Refuse any command outside the explicit allowlist before any work happens. */
export declare const dispatch: (commandInput: string | undefined) => Promise<void>;
export declare const run: () => Promise<void>;
