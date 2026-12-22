import { readdirSync, readFileSync, statSync } from 'node:fs'
import { join, resolve } from 'node:path'

const SRC = resolve(process.cwd(), 'src')
const SHARED = resolve(process.cwd(), '../../shelf-core/ui')

export const PAGE_SOURCE_DIRS = [SRC, SHARED]

export function walk(dir: string): string[] {
  return readdirSync(dir).flatMap((n) => {
    const p = join(dir, n)
    if (statSync(p).isDirectory()) return walk(p)
    return /\.(ts|tsx)$/.test(n) && !n.endsWith('.d.ts') ? [p] : []
  })
}

export function allPageSources(): string[] {
  return PAGE_SOURCE_DIRS.flatMap((d) => walk(d))
}

export function readPageSources(): { path: string; rel: string; text: string }[] {
  return PAGE_SOURCE_DIRS.flatMap((dir) =>
    walk(dir).map((p) => ({ path: p, rel: p.slice(dir.length + 1), text: readFileSync(p, 'utf8') })),
  )
}
