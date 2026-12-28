// The Tasks page only reads, so the development server forwards nothing but GET.
import { expect, it } from 'vitest'
import config from '../../vite.config'

it.each([['GET', undefined], ['POST', false], ['PUT', false], ['DELETE', false], ['PATCH', false]])('answers %s /backlog with %s', (method, answer) => {
  const entry = (config as any).server.proxy['/backlog']
  expect(entry.bypass({ method })).toBe(answer)
})
