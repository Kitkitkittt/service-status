/** One measured observation parsed from an Upptime history commit. */
export type Observation = {
    date?: string;
    responseTime: number;
};
/**
 * Parse the last measurement token in a commit subject. A missing author date is
 * retained as an undated observation for all-time Summary averages; dated plots
 * and windows filter it out later.
 */
export declare const parseObservation: (message: unknown) => Observation | undefined;
/** Parse a commit into an observation, preserving its author date when usable. */
export declare const parseCommitObservation: (item: unknown) => Observation | undefined;
