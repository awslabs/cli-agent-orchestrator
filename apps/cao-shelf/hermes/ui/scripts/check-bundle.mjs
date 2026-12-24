import { readFileSync, statSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const file = resolve(dirname(fileURLToPath(import.meta.url)), '../../desktop/plugin.js')
const MAX = 120 * 1024
const src = readFileSync(file, 'utf8')
const size = statSync(file).size
const problems = []

if (size >= MAX) problems.push(`bundle is ${size} bytes, limit ${MAX}`)
if (/dangerouslySetInnerHTML|\.innerHTML\s*=|insertAdjacentHTML|document\.write/.test(src)) problems.push('bundle contains an HTML injection sink')
if (/\bfetch\(\s*[`'"]https?:/.test(src) || /\b(XMLHttpRequest|WebSocket|EventSource|sendBeacon)\b/.test(src)) problems.push('bundle makes a network call that is not through the SDK')
if (/\bfetch\(/.test(src)) problems.push('bundle calls fetch directly; use pluginCtx.rest')

for (const m of src.matchAll(/https?:\/\/[^\s"'`)<>]+/g)) {
  if (!/^https?:\/\/(127\.0\.0\.1|localhost|www\.w3\.org|reactjs\.org|react\.dev)/.test(m[0])) problems.push(`unexpected absolute URL: ${m[0]}`)
}

// Only react, react/jsx-runtime and @hermes/plugin-sdk may be imported.
const ALLOWED = new Set(['react', 'react/jsx-runtime', 'react/jsx-dev-runtime', '@hermes/plugin-sdk'])
for (const m of src.matchAll(/import\s+(?:\{[^}]*\}|[^;{]*?)\s+from\s*["']([^"']+)["']/g)) {
  const specifier = m[1]
  if (specifier.startsWith('.') || specifier.startsWith('/')) continue
  const parts = specifier.split('/')
  const name = specifier.startsWith('@') ? parts.slice(0, 2).join('/') : parts[0]
  if (!ALLOWED.has(name) && !ALLOWED.has(specifier)) problems.push(`import of ${specifier} is not allowed (only ${[...ALLOWED].join(', ')})`)
}

// No dynamic import() or eval
if (/\bimport\s*\(/.test(src)) problems.push('bundle contains a dynamic import()')
if (/\beval\s*\(/.test(src)) problems.push('bundle calls eval()')
if (/\bnew\s+Function\s*\(/.test(src)) problems.push('bundle calls new Function()')

if (problems.length) {
  console.error('check-bundle FAILED:\n- ' + problems.join('\n- '))
  process.exit(1)
}
console.log(`check-bundle ok (${size} bytes)`)
