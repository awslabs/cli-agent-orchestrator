import { readdirSync, readFileSync } from 'node:fs'
import { join, resolve, relative } from 'node:path'
import { describe, expect, it } from 'vitest'

const sharedDir = resolve(__dirname, '..', '..', '..', '..', 'shelf-core', 'ui')

function walk(dir: string): string[] {
  const out: string[] = []
  for (const e of readdirSync(dir, { withFileTypes: true })) {
    if (e.isDirectory()) out.push(...walk(join(dir, e.name)))
    else out.push(join(dir, e.name))
  }
  return out
}

const FORBIDDEN = [
  /kiro\s*crew/i,
  /kirocrew/i,
  /kas\s+backend/i,
  /claude\s+backend/i,
  /install\.sh/i,
  /hermes/i,
]

// Only the top-level README and the generated top-level types.ts (its comments come from the schemas)
// are exempt; a hand-written logic/types.ts or hooks/README.md is checked like any other file.
export const EXEMPT = new Set(['README.md', 'types.ts'])

const files = walk(sharedDir)
  .map((f) => relative(sharedDir, f))
  .filter((rel) => !EXEMPT.has(rel))

describe('no host-specific words in shelf-core/ui/', () => {
  it('scans a non-empty list that includes known shared files', () => {
    expect(files.length).toBeGreaterThan(0)
    for (const known of ['format.ts', 'logic/shelf.ts', 'hooks/useShelf.ts']) {
      expect(files).toContain(known)
    }
  })
  for (const rel of files) {
    it(`${rel} has no host words`, () => {
      const text = readFileSync(join(sharedDir, rel), 'utf8')
      for (const re of FORBIDDEN) {
        expect(text).not.toMatch(re)
      }
    })
  }
})

describe('no-host-words: the rule itself', () => {
  it('exempts only the top-level README.md and types.ts', () => {
    expect(EXEMPT.has('types.ts')).toBe(true)
    expect(files).not.toContain('types.ts')
    for (const nested of ['logic/types.ts', 'hooks/README.md']) expect(EXEMPT.has(nested)).toBe(false)
  })
  it.each([
    'Kiro Crew did not answer',
    'see @kirocrew/app-sdk',
    'on the kas backend',
    'on the claude backend',
    'run install.sh again',
    'the Hermes desktop',
  ])('refuses %j', (sample) => {
    expect(FORBIDDEN.some((re) => re.test(sample))).toBe(true)
  })
  it('allows host-neutral text', () => {
    expect(FORBIDDEN.some((re) => re.test('This session has no conductor, so there is nothing to remote control.'))).toBe(false)
  })
})
