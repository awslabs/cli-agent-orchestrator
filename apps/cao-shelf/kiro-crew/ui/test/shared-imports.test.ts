import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'
import { checkFile, checkSource, walkTs, type Violation } from './check-shared-imports'

const SHARED = resolve(process.cwd(), '../../shelf-core/ui')

describe('shared-imports: file scan', () => {
  it('every shelf-core/ui/ source imports only allowed specifiers', () => {
    const files = walkTs(SHARED)
    expect(files.length).toBeGreaterThan(0)
    const violations: Violation[] = files.flatMap((f) => checkFile(f, SHARED))
    expect(violations.map((v) => `${v.file}:${v.line}:${v.col} ${v.specifier}`)).toEqual([])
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
  ]

  it.each(cases)('%s', (_label, source, expectedSpec) => {
    const vs = checkSource(source, 'test.ts')
    const specs = vs.map((v) => v.specifier)
    expect(specs).toContain(expectedSpec)
  })
})

describe('shared-imports: allowed specifiers', () => {
  const cases: [string, string][] = [
    ['react', "import React from 'react'\n"],
    ['react/jsx-runtime', "import { jsx } from 'react/jsx-runtime'\n"],
    ['shelf-core-ui alias', "import { fmtAge } from 'shelf-core-ui/format'\n"],
    ['relative ./x', "import { foo } from './bar'\n"],
    ['relative ../x from subfolder (stays inside)', "import { foo } from '../bar'\n"],
    ['plain string not an import', "const s = '@kirocrew/app-sdk'\n"],
  ]

  it.each(cases)('%s', (_label, source) => {
    const fileName = 'sub/test.ts'
    const fileAbsolute = resolve(SHARED, fileName)
    const vs = checkSource(source, fileName, fileAbsolute)
    expect(vs).toEqual([])
  })
})
