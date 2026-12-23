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

const files = walk(sharedDir)
  .filter((f) => !f.endsWith('/README.md') && !f.endsWith('/types.ts'))
  .map((f) => relative(sharedDir, f))

describe('no host-specific words in shelf-core/ui/', () => {
  for (const rel of files) {
    it(`${rel} has no host words`, () => {
      const text = readFileSync(join(sharedDir, rel), 'utf8')
      for (const re of FORBIDDEN) {
        expect(text).not.toMatch(re)
      }
    })
  }
})
