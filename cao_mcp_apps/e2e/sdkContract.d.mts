export function checkViewFrame(frame: unknown): string[];
export function checkResult(method: string, result: unknown): string[];
export function isViewRequest(method: string): boolean;
export function describeProblems(problems: string[]): string;
export const INVALID_REQUEST_ERROR_CODE: number;
