import type { StopExecuteResponse } from '../types'

export type StopTarget = { scope: 'stale' } | { scope: 'named'; name: string }

export const OUTCOME: Record<StopExecuteResponse['results'][number]['outcome'], string> = {
  stopped: 'stopped',
  skipped_changed: 'skipped, it changed since the list was made',
  skipped_working: 'skipped, it is working or waiting',
  skipped_not_in_plan: 'skipped, it was not in the list',
  not_found: 'already gone',
  failed: 'failed',
}

export function isWorkingSession(s: { working: boolean }): boolean {
  return s.working
}
