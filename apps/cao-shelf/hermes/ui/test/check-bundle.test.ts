import { describe, expect, it } from 'vitest'
import { findProblems } from '../scripts/check-bundle.mjs'

describe('findProblems', () => {
  const ok = (src: string) => findProblems(src, 100)
  const fail = (src: string) => findProblems(src, 100)

  it('allows react', () => {
    expect(ok("import React from 'react'")).toEqual([])
  })

  it('allows react/jsx-runtime', () => {
    expect(ok("import { jsx } from 'react/jsx-runtime'")).toEqual([])
  })

  it('allows react/jsx-dev-runtime', () => {
    expect(ok("import { jsx } from 'react/jsx-dev-runtime'")).toEqual([])
  })

  it('allows @hermes/plugin-sdk', () => {
    expect(ok("import { Button } from '@hermes/plugin-sdk'")).toEqual([])
  })

  it('refuses react/compiler-runtime', () => {
    expect(fail("import rt from 'react/compiler-runtime'")).toEqual(
      expect.arrayContaining([expect.stringContaining('react/compiler-runtime')])
    )
  })

  it('refuses a relative import', () => {
    expect(fail("import x from './chunk.js'")).toEqual(
      expect.arrayContaining([expect.stringContaining('./chunk.js')])
    )
  })

  it('refuses an absolute import', () => {
    expect(fail("import x from '/abs.js'")).toEqual(
      expect.arrayContaining([expect.stringContaining('/abs.js')])
    )
  })

  it('refuses a side-effect import', () => {
    expect(fail("import 'lodash'")).toEqual(
      expect.arrayContaining([expect.stringContaining('lodash')])
    )
  })

  it('refuses export * from', () => {
    expect(fail("export * from 'lodash'")).toEqual(
      expect.arrayContaining([expect.stringContaining('lodash')])
    )
  })

  it('refuses export { a } from (double quotes)', () => {
    expect(fail('export { a } from "lodash"')).toEqual(
      expect.arrayContaining([expect.stringContaining('lodash')])
    )
  })

  it('refuses a multi-line import', () => {
    const src = "import {\n  a,\n  b\n} from 'lodash'"
    expect(fail(src)).toEqual(
      expect.arrayContaining([expect.stringContaining('lodash')])
    )
  })

  it('reports size over limit', () => {
    expect(findProblems('', 200_000)).toEqual(
      expect.arrayContaining([expect.stringContaining('bytes')])
    )
  })

  it('detects dangerouslySetInnerHTML', () => {
    expect(fail('dangerouslySetInnerHTML')).toEqual(
      expect.arrayContaining([expect.stringContaining('HTML injection')])
    )
  })

  it('detects fetch(', () => {
    expect(fail("fetch('http://evil.com')")).toEqual(
      expect.arrayContaining([expect.stringContaining('fetch')])
    )
  })

  it('detects dynamic import()', () => {
    expect(fail("import('./mod.js')")).toEqual(
      expect.arrayContaining([expect.stringContaining('dynamic import')])
    )
  })

  it('detects eval()', () => {
    expect(fail('eval("code")')).toEqual(
      expect.arrayContaining([expect.stringContaining('eval')])
    )
  })
})
