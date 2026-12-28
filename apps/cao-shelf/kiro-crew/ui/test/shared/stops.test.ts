import { describe, expect, it } from 'vitest'
import { OUTCOME } from 'shelf-core-ui/logic/stops'

describe('OUTCOME map', () => {
  it('maps stopped', () => expect(OUTCOME.stopped).toBe('stopped'))
  it('maps skipped_changed', () => expect(OUTCOME.skipped_changed).toContain('changed'))
  it('maps skipped_working', () => expect(OUTCOME.skipped_working).toContain('working'))
  it('maps skipped_not_in_plan', () => expect(OUTCOME.skipped_not_in_plan).toContain('not in the list'))
  it('maps not_found', () => expect(OUTCOME.not_found).toBe('already gone'))
  it('maps failed', () => expect(OUTCOME.failed).toBe('failed'))

  it('covers every outcome value', () => {
    const keys = ['stopped', 'skipped_changed', 'skipped_working', 'skipped_not_in_plan', 'not_found', 'failed'] as const
    for (const k of keys) expect(OUTCOME[k]).toBeTruthy()
  })
})
