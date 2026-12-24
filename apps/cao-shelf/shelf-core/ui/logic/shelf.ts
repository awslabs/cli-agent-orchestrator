import { ageWords, hours } from '../format'
import type { Session, ShelfResponse, Terminal } from '../types'

export type TierKey = 'needs_you' | 'live' | 'parked' | 'stale'
export type TierVisibility = Record<TierKey, boolean>

export const DEFAULT_TIERS: TierVisibility = { needs_you: true, live: true, parked: true, stale: false }

export const TIER_KEY = 'cao-shelf:tiers'

export function loadTiers(): TierVisibility {
  try {
    const raw = JSON.parse(localStorage.getItem(TIER_KEY) ?? 'null') as Partial<TierVisibility> | null
    if (raw && typeof raw === 'object') {
      return {
        needs_you: raw.needs_you ?? DEFAULT_TIERS.needs_you,
        live: raw.live ?? DEFAULT_TIERS.live,
        parked: raw.parked ?? DEFAULT_TIERS.parked,
        stale: raw.stale ?? DEFAULT_TIERS.stale,
      }
    }
  } catch {
    /* unreadable: use defaults */
  }
  return DEFAULT_TIERS
}

export type Problem = { kind: 'unreachable' | 'auth' | 'incompatible' | 'error' | 'address'; text: string }

export function caoProblem(d: ShelfResponse): Problem | null {
  if (d.cao.reachable) return null
  const url = d.cao.base_url
  switch (d.cao.error?.code) {
    case 'cao_auth_required':
      return { kind: 'auth', text: 'CAO answered 401 or 403: it has authentication on. This version of the CAO Shelf cannot sign in to an auth-enabled CAO.' }
    case 'cao_incompatible':
      return { kind: 'incompatible', text: `CAO at ${url} answered in a shape this version does not understand: ${d.cao.error.message}` }
    case 'cao_error':
      return { kind: 'error', text: `CAO at ${url} returned an error: ${d.cao.error.message}` }
    case 'forbidden_host':
      return { kind: 'address', text: `The CAO address ${url} is not allowed. Only http on 127.0.0.1, localhost or ::1 works. Change it in Settings.` }
    default:
      return { kind: 'unreachable', text: `CAO is not reachable at ${url}.` }
  }
}

/** Ages are computed from `last_active` against `now` (the page's ticking clock), not read from the
 *  shelf, so they keep moving between polls while the backend answers "unchanged". */
export function statusText(t: Terminal, now: string): string {
  const age = ageWords(t.last_active, now)
  const known = age !== 'age unknown'
  switch (t.status) {
    case 'idle':
      return known ? `idle ${age}` : 'idle, age unknown'
    case 'waiting_user_answer':
      return known ? `waiting about ${age}` : 'waiting, age unknown'
    case 'unknown':
      return known ? `status unknown, idle ${age}` : 'status unknown, age unknown'
    default:
      return t.status
  }
}

/** The tier Badge's variant: the host's text-safe colours, never a raw status hue as text. */
export function tagVariant(s: Session): 'warn' | 'err' | 'ok' | 'muted' {
  if (s.tier === 'needs_you') return s.tier_reason === 'error' ? 'err' : 'warn'
  return s.tier === 'live' ? 'ok' : 'muted'
}

export function tagText(s: Session, now: string): string {
  const age = ageWords(s.last_active, now)
  switch (s.tier) {
    case 'needs_you':
      return s.tier_reason === 'error' ? 'NEEDS YOU, error' : 'NEEDS YOU'
    case 'live':
      return 'LIVE'
    case 'parked':
      if (s.tier_reason === 'age_unknown') return 'PARKED, age unknown'
      return s.warm ? `WARM, idle ${age}` : `PARKED, idle ${age}`
    default:
      return `STALE, idle ${age}`
  }
}

export const POLL_NOTE: Record<Session['poll_class'], string> = { hot: ' (read every poll)', parked: ' (read about every 15 s)', stale: ' (read about every 60 s)' }

export const TIER_WORD: Record<Session['tier'], string> = { needs_you: 'needs you', live: 'live', parked: 'parked', stale: 'stale' }

export const MAX_CHIPS = 5

export const NAME_RE = /^[A-Za-z0-9][A-Za-z0-9_-]{0,58}$/

/** The model ID rule of the Start request: the same as `StartRequest.model` in actions.schema.json
 *  (and CAO's MODEL_ID_RE). Anchored, so `MODEL_RE.test(v)` checks the whole value. */
export const MODEL_MAX = 128
export const MODEL_RE = /^[A-Za-z0-9._:/-]+$/

/** Why the typed model is refused, or null when it is empty (no model) or valid. */
export function modelProblem(value: string): string | null {
  const v = value.trim()
  if (v === '') return null
  if (v.length > MODEL_MAX || !MODEL_RE.test(v))
    return 'Letters, digits, dot, underscore, colon, slash and dash only, up to 128 characters.'
  return null
}

export function startModel(value: string): string | undefined {
  const v = value.trim()
  return v === '' ? undefined : v
}

/** What the Start dialog says when CAO started the session but did not apply the chosen model
 *  (`model_honored: false`): for example a provider that pins its own model, a native-agent
 *  profile, or a same-key retry with a changed model that sees an older session. */
export function modelNotApplied(session: string, model: string): string {
  return `Session ${session} started, but CAO did not apply the model "${model}", so the session runs with a different model. Some providers and profiles set their own model.`
}

export function groupByTier(sessions: Session[]): Record<TierKey, Session[]> {
  const g: Record<TierKey, Session[]> = { needs_you: [], live: [], parked: [], stale: [] }
  for (const s of sessions) g[s.tier].push(s)
  return g
}

export function tierItems(data: ShelfResponse): Array<[TierKey, string, number]> {
  const t = data.counts.by_tier
  return [
    ['needs_you', 'Needs you', t.needs_you],
    ['live', 'Live', t.live],
    ['parked', 'Parked', t.parked],
    ['stale', `Stale, over ${hours(data.thresholds.stale_hours)} h`, t.stale],
  ]
}

/** One key per opened dialog: a retry of the same Start sends it again, so CAO and the backend can
 *  tell the retry from a second launch. A new dialog gets a new key. */
export function newStartKey(): string {
  const c = (globalThis as { crypto?: { randomUUID?: () => string } }).crypto
  if (c?.randomUUID) return c.randomUUID()
  return `k${Math.random().toString(36).slice(2)}${Math.random().toString(36).slice(2)}${Date.now().toString(36)}`.padEnd(20, '0')
}
