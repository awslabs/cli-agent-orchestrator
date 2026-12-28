import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'
import { relative } from 'node:path'
import { ALLOWED_FILE, checkFile, checkSource, walkAll, walkTs, type Violation } from './check-shared-imports'

const SHARED = resolve(process.cwd(), '../../shelf-core/ui')

describe('shared-imports: file scan', () => {
  it('every shelf-core/ui/ source imports only allowed specifiers', () => {
    const files = walkTs(SHARED)
    expect(files.length).toBeGreaterThan(0)
    const rel = files.map((f) => relative(SHARED, f))
    for (const known of ['format.ts', 'logic/shelf.ts', 'hooks/useShelf.ts']) {
      expect(rel).toContain(known)
    }
    const violations: Violation[] = files.flatMap((f) => checkFile(f, SHARED))
    expect(violations.map((v) => `${v.file}:${v.line}:${v.col} ${v.specifier}`)).toEqual([])
  })
})

describe('shared-imports: file types', () => {
  it('the shared folder holds only .ts, .tsx and .md files (no .d.ts, .js, .mts, .cts, .json, .css)', () => {
    const odd = walkAll(SHARED).filter((p) => !ALLOWED_FILE.test(p)).map((p) => relative(SHARED, p))
    expect(odd).toEqual([])
  })
  it.each(['a.mts', 'a.cts', 'a.d.ts', 'a.d.mts', 'a.js', 'a.mjs', 'a.json', 'a.css'])('refuses %s', (name) => {
    expect(ALLOWED_FILE.test(name)).toBe(false)
  })
  it.each(['a.ts', 'a.tsx', 'README.md'])('allows %s', (name) => {
    expect(ALLOWED_FILE.test(name)).toBe(true)
  })
})

describe('shared-imports: refused specifiers', () => {
  const cases: [string, string, string][] = [
    [
      'adjacent statements: first is host, second is react',
      "import '@kirocrew/app-sdk/ui'\nimport { x } from 'react'\n",
      '@kirocrew/app-sdk/ui',
    ],
    [
      'dynamic import inside a function',
      "export function f() { return import('@kirocrew/app-sdk') }\nimport { useId } from 'react'\n",
      '@kirocrew/app-sdk',
    ],
    ['no whitespace', "import{X}from'@kirocrew/app-sdk'\n", '@kirocrew/app-sdk'],
    [
      'multiline import',
      "import {\n X\n} from\n '@hermes/plugin-sdk'\n",
      '@hermes/plugin-sdk',
    ],
    ['require', "require('lucide-react')\n", 'lucide-react'],
    ['dynamic template', "import(`@kirocrew/${n}`)\n", '<non-literal>'],
    ['dynamic variable', 'import(name)\n', '<non-literal>'],
    [
      'import type node',
      "type T = import('@tanstack/react-query').Q\n",
      '@tanstack/react-query',
    ],
    [
      'import equals require',
      "import x = require('@kirocrew/app-sdk')\n",
      '@kirocrew/app-sdk',
    ],
    ['react-dom', "import { createRoot } from 'react-dom/client'\n", 'react-dom/client'],
    ['react-dom bare', "import type { FC } from 'react-dom'\n", 'react-dom'],
    ['reactive-x', "import x from 'reactive-x'\n", 'reactive-x'],
    [
      'relative escape to host',
      "import x from '../../kiro-crew/ui/src/api'\n",
      '../../kiro-crew/ui/src/api',
    ],
    ['relative escape one level up', "import x from '../cao_shelf/x'\n", '../cao_shelf/x'],
    [
      'alias escape to host',
      "import x from 'shelf-core-ui/../../kiro-crew/ui/src/api'\n",
      'shelf-core-ui/../../kiro-crew/ui/src/api',
    ],
    ['re-export star', "export * from '@kirocrew/app-sdk'\n", '@kirocrew/app-sdk'],
    [
      'vite import.meta.glob',
      "const m = import.meta.glob('../../kiro-crew/ui/src/api.ts', { eager: true })\n",
      'import.meta.glob()',
    ],
    [
      'asset URL outside the shared folder',
      "const u = new URL('../../kiro-crew/ui/src/api.ts', import.meta.url)\n",
      '../../kiro-crew/ui/src/api.ts',
    ],
    [
      'triple-slash path reference outside the shared folder',
      '/// <reference path="../../kiro-crew/ui/src/sdk.d.ts" />\nexport {}\n',
      '/// <reference path="../../kiro-crew/ui/src/sdk.d.ts">',
    ],
    [
      'triple-slash types reference',
      '/// <reference types="@kirocrew/app-sdk" />\nexport {}\n',
      '/// <reference types="@kirocrew/app-sdk">',
    ],
  ]

  it.each(cases)('%s', (_label, source, expectedSpec) => {
    const vs = checkSource(source, 'test.ts')
    expect(vs.length).toBeGreaterThan(0)
    const specs = vs.map((v) => v.specifier)
    expect(specs).toContain(expectedSpec)
  })
})

describe('shared-imports: plain JavaScript is parsed too', () => {
  it('refuses a host import in a .mjs file', () => {
    expect(checkSource("import x from '@kirocrew/app-sdk'\n", 'x.mjs').map((v) => v.specifier)).toEqual([
      '@kirocrew/app-sdk',
    ])
  })
})

describe('shared-imports: allowed specifiers', () => {
  const cases: [string, string][] = [
    ['react', "import React from 'react'\n"],
    ['react/jsx-runtime', "import { jsx } from 'react/jsx-runtime'\n"],
    ['shelf-core-ui alias', "import { fmtAge } from 'shelf-core-ui/format'\n"],
    ['shelf-core-ui alias with a subfolder', "import { a } from 'shelf-core-ui/logic/../format'\n"],
    ['relative ./x', "import { foo } from './bar'\n"],
    ['relative ../x from subfolder (stays inside)', "import { foo } from '../bar'\n"],
    ['plain string not an import', "const s = '@kirocrew/app-sdk'\n"],
    ['triple-slash lib reference', '/// <reference lib="dom" />\nexport {}\n'],
    ['asset URL inside the shared folder', "const u = new URL('./icon.svg', import.meta.url)\n"],
  ]

  it.each(cases)('%s', (_label, source) => {
    const fileName = 'sub/test.ts'
    const fileAbsolute = resolve(SHARED, fileName)
    const vs = checkSource(source, fileName, fileAbsolute)
    expect(vs).toEqual([])
  })
})
