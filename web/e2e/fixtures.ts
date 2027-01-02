import type { Page } from '@playwright/test'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

// Canned API answers for the e2e suite: three sessions, four mock agents, inbox
// messages and one flow, recorded from a demo server and stripped of host paths.
// The agents' full output and the reviewer's approval prompt (it is waiting for
// an answer) are written by hand. Keys are "METHOD /path?query"; a key without
// the query also matches.
type Recorded = Record<string, { status: number; body: unknown }>
const RECORDED: Recorded = JSON.parse(
  readFileSync(fileURLToPath(new URL('./fixtures/api.json', import.meta.url)), 'utf8'),
)

// The backlog of the Tasks page, written by hand. It is off unless a test calls mockBacklog.
export const BACKLOG = JSON.parse(
  readFileSync(fileURLToPath(new URL('./fixtures/backlog.json', import.meta.url)), 'utf8'),
)

/** Turns the backlog on, after mockApi. `refused` answers as the server does behind a proxy. */
export async function mockBacklog(page: Page, { refused = false, overview = BACKLOG.overview } = {}): Promise<string[]> {
  const calls: string[] = []
  await page.clock.setFixedTime(new Date(BACKLOG.now))
  await page.route(url => url.pathname.startsWith('/backlog/'), route => {
    const path = new URL(route.request().url()).pathname
    calls.push(`${route.request().method()} ${path}`)
    if (refused) return route.fulfill({ status: 403, json: { detail: 'direct local backlog access required' } })
    const json = { status: BACKLOG.status, workplaces: BACKLOG.workplaces, overview }[path.split('/').pop()!]
    return json ? route.fulfill({ json }) : route.fulfill({ status: 404, json: { detail: 'Not Found' } })
  })
  return calls
}

// Path prefixes the UI calls on cao-server (mirrors vite.config.ts's dev proxy).
const API = /^\/(health|sessions|terminals|agents|settings|flows|memory|graph|workflows|fleet|plugins|skills|backlog)(\/|$)/

// The recorded timestamps are from 2026-11-30 around 08:40Z; freezing "now"
// a few minutes later keeps every relative time ("5m ago") stable.
export const FIXED_NOW = new Date('2026-11-30T08:45:00Z')

export interface ApiLog {
  /** GETs the fixture has no answer for. */
  unknown: string[]
  /** Every non-GET call, as "METHOD /path?query". */
  writes: string[]
  /** Every API call, with the time it was made. */
  calls: { at: number; what: string }[]
}

export async function mockApi(page: Page): Promise<ApiLog> {
  const log: ApiLog = { unknown: [], writes: [], calls: [] }
  await page.clock.setFixedTime(FIXED_NOW)
  await page.route(url => API.test(url.pathname), async route => {
    const req = route.request()
    const url = new URL(req.url())
    const method = req.method()
    log.calls.push({ at: Date.now(), what: `${method} ${url.pathname}${url.search}` })
    if (method !== 'GET') {
      log.writes.push(`${method} ${url.pathname}${url.search}`)
      return route.fulfill({ status: 200, json: { success: true } })
    }
    const hit = RECORDED[`GET ${url.pathname}${url.search}`] ?? RECORDED[`GET ${url.pathname}`]
    if (hit) return route.fulfill({ status: hit.status, json: hit.body })
    log.unknown.push(`GET ${url.pathname}${url.search}`)
    return route.fulfill({ status: 404, json: { detail: 'not in the e2e fixture' } })
  })
  return log
}
