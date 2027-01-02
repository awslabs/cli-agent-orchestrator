import { readFileSync, statSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

// The bundle is not minified, so it can be read in review. The page holds every machine's
// sections (#2040) and the Kiro Crew parity (#2048): 161,174 bytes (157.4 KiB) at #2048, over the
// 120 KiB this limit was before. 176 KiB is the smallest round limit (a multiple of 16 KiB) that
// leaves sensible headroom: 19,050 bytes, about 12 % of the bundle. 160 KiB would leave 2.6 KiB,
// less than one feature. Raise it again only with a reason in the PR (CODEOWNERS owns this file).
const MAX = 176 * 1024
const ALLOWED = new Set(['react', 'react/jsx-runtime', 'react/jsx-dev-runtime', '@hermes/plugin-sdk'])

// Every static module specifier: `import ... from 'x'`, `import 'x'`, `export * [as n] from 'x'` and
// `export { ... } from 'x'`, with or without spaces (minified output has none). The import clause may
// hold only the characters of one, so a match does not run on into a later statement.
const specifierRe = /\bimport\s*(?:[\w$*{}\s,]+?\s*from\s*)?["']([^"']+)["']|\bexport\s*(?:\*(?:\s*as\s+[\w$]+)?|\{[\w$\s,]*\})\s*from\s*["']([^"']+)["']/g

export function findProblems(src, size) {
  const problems = []

  if (size >= MAX) problems.push(`bundle is ${size} bytes, limit ${MAX}`)
  if (/dangerouslySetInnerHTML|\.innerHTML\s*=|insertAdjacentHTML|document\.write/.test(src)) problems.push('bundle contains an HTML injection sink')
  if (/\bfetch\(\s*[`'"]https?:/.test(src) || /\b(XMLHttpRequest|WebSocket|EventSource|sendBeacon)\b/.test(src)) problems.push('bundle makes a network call that is not through the SDK')
  if (/\bfetch\(/.test(src)) problems.push('bundle calls fetch directly; use pluginCtx.rest')

  for (const m of src.matchAll(/https?:\/\/[^\s"'`)<>]+/g)) {
    if (!/^https?:\/\/(127\.0\.0\.1|localhost|www\.w3\.org|reactjs\.org|react\.dev)/.test(m[0])) problems.push(`unexpected absolute URL: ${m[0]}`)
  }

  for (const m of src.matchAll(specifierRe)) {
    const specifier = m[1] ?? m[2]
    if (specifier.startsWith('.') || specifier.startsWith('/')) {
      problems.push(`relative or absolute import "${specifier}"; the bundle must be one file`)
    } else if (!ALLOWED.has(specifier)) {
      problems.push(`import of ${specifier} is not allowed (only ${[...ALLOWED].join(', ')})`)
    }
  }

  if (/\bimport\s*\(/.test(src)) problems.push('bundle contains a dynamic import()')
  if (/\beval\s*\(/.test(src)) problems.push('bundle calls eval()')
  if (/\bnew\s+Function\s*\(/.test(src)) problems.push('bundle calls new Function()')

  return problems
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const file = resolve(dirname(fileURLToPath(import.meta.url)), '../../desktop/plugin.js')
  const src = readFileSync(file, 'utf8')
  const size = statSync(file).size
  const problems = findProblems(src, size)

  if (problems.length) {
    console.error('check-bundle FAILED:\n- ' + problems.join('\n- '))
    process.exit(1)
  }
  console.log(`check-bundle ok (${size} bytes)`)
}
