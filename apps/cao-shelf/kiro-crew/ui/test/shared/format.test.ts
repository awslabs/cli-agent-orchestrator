import { describe, expect, it } from 'vitest'
import { helperName } from 'shelf-core-ui/format'

describe('helperName', () => {
  it('returns the label when it is a real string', () => {
    expect(helperName('worker', 'abcdef')).toBe('worker')
  })

  it('falls back for null', () => {
    expect(helperName(null, 'abcdef')).toBe('helper abcd')
  })

  it('falls back for an empty string', () => {
    expect(helperName('', 'abcdef')).toBe('helper abcd')
  })

  it('falls back for a whitespace-only string', () => {
    expect(helperName('  ', 'abcdef')).toBe('helper abcd')
  })
})
