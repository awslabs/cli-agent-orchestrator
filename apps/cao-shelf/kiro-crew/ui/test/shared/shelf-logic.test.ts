import { describe, expect, it } from 'vitest'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import {
  caoProblem,
  DEFAULT_TIERS,
  groupByTier,
  loadTiers,
  MAX_CHIPS,
  MODEL_MAX,
  MODEL_RE,
  modelProblem,
  NAME_RE,
  newStartKey,
  POLL_NOTE,
  startModel,
  statusText,
  tagText,
  tagVariant,
  TIER_KEY,
  tierItems,
  TIER_WORD,
  type TierKey,
} from 'shelf-core-ui/logic/shelf'
import type { Session, Terminal } from 'shelf-core-ui/types'
import { busy, quiet } from '../helpers'

const terminal = (over: Partial<Terminal> = {}): Terminal => ({
  id: 'aaaa0001',
  label: 'coder-1',
  status: 'idle',
  role: 'helper',
  profile: null,
  provider: 'claude-code',
  idle_seconds: 7200,
  pending_inbox_count: 0,
  caller_id: 'b2ce9908',
  orphan: false,
  last_active: '2026-11-15T10:00:00Z',
  ...over,
})

const session = (over: Partial<Session> = {}): Session => ({
  name: 'test-session',
  cao_name: 'cao-test-session',
  conductor: terminal({ id: 'b2ce9908', role: 'conductor', label: 'conductor' }),
  conductor_missing: false,
  helpers: [],
  terminal_count: 1,
  asks: [],
  relay: null,
  in_flight: null,
  tier: 'live',
  tier_reason: 'processing',
  idle_seconds: 7200,
  warm: false,
  poll_class: 'hot',
  last_active: '2026-11-15T10:00:00Z',
  history_count: null,
  ...over,
})

const NOW = '2026-11-15T12:00:00Z'

describe('caoProblem', () => {
  it('returns null when CAO is reachable', () => {
    expect(caoProblem(quiet())).toBeNull()
  })

  it('maps cao_auth_required to auth', () => {
    const d = quiet()
    d.cao = { ...d.cao, reachable: false, error: { code: 'cao_auth_required', message: 'x', retryable: false } }
    const p = caoProblem(d)
    expect(p?.kind).toBe('auth')
    expect(p?.text).toContain('401 or 403')
  })

  it('maps cao_incompatible to incompatible', () => {
    const d = quiet()
    d.cao = { ...d.cao, reachable: false, error: { code: 'cao_incompatible', message: '/sessions is not a list', retryable: false } }
    const p = caoProblem(d)
    expect(p?.kind).toBe('incompatible')
    expect(p?.text).toContain('/sessions is not a list')
  })

  it('maps cao_error to error', () => {
    const d = quiet()
    d.cao = { ...d.cao, reachable: false, error: { code: 'cao_error', message: 'CAO answered 500', retryable: true } }
    const p = caoProblem(d)
    expect(p?.kind).toBe('error')
    expect(p?.text).toContain('CAO answered 500')
  })

  it('maps forbidden_host to address', () => {
    const d = quiet()
    d.cao = { ...d.cao, reachable: false, error: { code: 'forbidden_host', message: 'x', retryable: false } }
    expect(caoProblem(d)?.kind).toBe('address')
  })

  it('maps unknown error to unreachable', () => {
    const d = quiet()
    d.cao = { ...d.cao, reachable: false, error: null }
    expect(caoProblem(d)?.kind).toBe('unreachable')
  })
})

describe('statusText', () => {
  it('idle with known age', () => {
    expect(statusText(terminal({ status: 'idle' }), NOW)).toBe('idle 2 h')
  })

  it('idle with unknown age', () => {
    expect(statusText(terminal({ status: 'idle', last_active: '' }), NOW)).toBe('idle, age unknown')
  })

  it('waiting_user_answer with known age', () => {
    expect(statusText(terminal({ status: 'waiting_user_answer' }), NOW)).toBe('waiting about 2 h')
  })

  it('waiting_user_answer with unknown age', () => {
    expect(statusText(terminal({ status: 'waiting_user_answer', last_active: '' }), NOW)).toBe('waiting, age unknown')
  })

  it('unknown status with known age', () => {
    expect(statusText(terminal({ status: 'unknown' }), NOW)).toBe('status unknown, idle 2 h')
  })

  it('unknown status with unknown age', () => {
    expect(statusText(terminal({ status: 'unknown', last_active: '' }), NOW)).toBe('status unknown, age unknown')
  })

  it('processing passes through as-is', () => {
    expect(statusText(terminal({ status: 'processing' }), NOW)).toBe('processing')
  })

  it('error passes through as-is', () => {
    expect(statusText(terminal({ status: 'error' }), NOW)).toBe('error')
  })

  it('completed passes through as-is', () => {
    expect(statusText(terminal({ status: 'completed' }), NOW)).toBe('completed')
  })
})

describe('tagVariant', () => {
  it('needs_you with error gives err', () => {
    expect(tagVariant(session({ tier: 'needs_you', tier_reason: 'error' }))).toBe('err')
  })

  it('needs_you without error gives warn', () => {
    expect(tagVariant(session({ tier: 'needs_you', tier_reason: 'waiting_user_answer' }))).toBe('warn')
  })

  it('live gives ok', () => {
    expect(tagVariant(session({ tier: 'live' }))).toBe('ok')
  })

  it('parked gives muted', () => {
    expect(tagVariant(session({ tier: 'parked' }))).toBe('muted')
  })

  it('stale gives muted', () => {
    expect(tagVariant(session({ tier: 'stale' }))).toBe('muted')
  })
})

describe('tagText', () => {
  it('needs_you', () => expect(tagText(session({ tier: 'needs_you' }), NOW)).toBe('NEEDS YOU'))
  it('needs_you error', () => expect(tagText(session({ tier: 'needs_you', tier_reason: 'error' }), NOW)).toBe('NEEDS YOU, error'))
  it('live', () => expect(tagText(session({ tier: 'live' }), NOW)).toBe('LIVE'))
  it('parked age_unknown', () => expect(tagText(session({ tier: 'parked', tier_reason: 'age_unknown' }), NOW)).toBe('PARKED, age unknown'))
  it('parked warm', () => expect(tagText(session({ tier: 'parked', warm: true }), NOW)).toMatch(/^WARM, idle/))
  it('parked cold', () => expect(tagText(session({ tier: 'parked', warm: false }), NOW)).toMatch(/^PARKED, idle/))
  it('stale', () => expect(tagText(session({ tier: 'stale' }), NOW)).toMatch(/^STALE, idle/))
})

describe('groupByTier', () => {
  it('groups sessions by tier', () => {
    const sessions = busy().sessions
    const g = groupByTier(sessions)
    expect(g.needs_you.length + g.live.length + g.parked.length + g.stale.length).toBe(sessions.length)
    for (const s of g.needs_you) expect(s.tier).toBe('needs_you')
  })
})

describe('tierItems', () => {
  it('returns four tier entries', () => {
    const items = tierItems(quiet())
    expect(items).toHaveLength(4)
    expect(items[0][0]).toBe('needs_you')
    expect(items[3][0]).toBe('stale')
  })
})

describe('loadTiers', () => {
  it('returns defaults when storage is empty', () => {
    expect(loadTiers()).toEqual(DEFAULT_TIERS)
  })

  it('reads from localStorage', () => {
    localStorage.setItem(TIER_KEY, JSON.stringify({ needs_you: false, live: true, parked: true, stale: true }))
    expect(loadTiers().needs_you).toBe(false)
    expect(loadTiers().stale).toBe(true)
    localStorage.removeItem(TIER_KEY)
  })

  it('fills missing keys with defaults', () => {
    localStorage.setItem(TIER_KEY, JSON.stringify({ needs_you: false }))
    const t = loadTiers()
    expect(t.needs_you).toBe(false)
    expect(t.live).toBe(true)
    localStorage.removeItem(TIER_KEY)
  })
})

describe('NAME_RE', () => {
  it('accepts valid names', () => {
    expect(NAME_RE.test('my-session')).toBe(true)
    expect(NAME_RE.test('a')).toBe(true)
    expect(NAME_RE.test('A0_b-c')).toBe(true)
  })

  it('rejects invalid names', () => {
    expect(NAME_RE.test('')).toBe(false)
    expect(NAME_RE.test('-start')).toBe(false)
    expect(NAME_RE.test('bad name!')).toBe(false)
    expect(NAME_RE.test('a'.repeat(60))).toBe(false)
  })
})

describe('newStartKey', () => {
  it('returns a string of at least 16 characters', () => {
    const k = newStartKey()
    expect(typeof k).toBe('string')
    expect(k.length).toBeGreaterThanOrEqual(16)
  })
})

describe('constants', () => {
  it('MAX_CHIPS is 5', () => expect(MAX_CHIPS).toBe(5))
  it('TIER_WORD covers all tiers', () => {
    const keys: TierKey[] = ['needs_you', 'live', 'parked', 'stale']
    for (const k of keys) expect(TIER_WORD[k]).toBeTruthy()
  })
  it('POLL_NOTE covers all poll classes', () => {
    for (const k of ['hot', 'parked', 'stale'] as const) expect(POLL_NOTE[k]).toBeTruthy()
  })
})

describe('modelProblem', () => {
  it('returns null for empty and whitespace-only', () => {
    expect(modelProblem('')).toBeNull()
    expect(modelProblem('  ')).toBeNull()
  })

  it('returns null for a valid model', () => {
    expect(modelProblem('claude-sonnet-4-6')).toBeNull()
    expect(modelProblem('vendor/model:1.0')).toBeNull()
    expect(modelProblem('  vendor/model:1.0  ')).toBeNull()
  })

  it('returns an error for a 129-character value', () => {
    expect(modelProblem('a'.repeat(129))).toBeTruthy()
  })

  it('returns an error for bad characters', () => {
    expect(modelProblem('has space')).toBeTruthy()
    expect(modelProblem('semi;colon')).toBeTruthy()
  })

  it('allows exactly 128 characters', () => {
    expect(modelProblem('a'.repeat(128))).toBeNull()
  })
})

describe('startModel', () => {
  it('returns undefined for empty and whitespace', () => {
    expect(startModel('')).toBeUndefined()
    expect(startModel('   ')).toBeUndefined()
  })

  it('returns the trimmed value for a valid model', () => {
    expect(startModel('  claude-sonnet-4-6  ')).toBe('claude-sonnet-4-6')
  })
})

describe('MODEL_RE checks the whole value', () => {
  it.each(['claude-sonnet-4-6', 'vendor/model:1.0', 'a_b', 'us.anthropic.claude-opus-4-5'])('accepts %j', (v) => {
    expect(MODEL_RE.test(v)).toBe(true)
    expect(modelProblem(v)).toBeNull()
  })
  it.each(['has space', 'tab\tin', 'semi;colon', 'quote"', 'ok-then space'])('refuses %j', (v) => {
    expect(MODEL_RE.test(v)).toBe(false)
    expect(modelProblem(v)).not.toBeNull()
  })
})

describe('MODEL_RE and MODEL_MAX agree with the schema', () => {
  const schema = JSON.parse(
    readFileSync(resolve(process.cwd(), '../../shelf-core/schemas/actions.schema.json'), 'utf8'),
  )

  for (const defName of ['StartRequest', 'RelayStart'] as const) {
    it(`${defName}.model pattern matches MODEL_RE`, () => {
      const prop = schema.$defs[defName].properties.model
      expect(prop).toBeDefined()
      expect(prop.pattern).toBe(MODEL_RE.source)
    })

    it(`${defName}.model maxLength matches MODEL_MAX`, () => {
      const prop = schema.$defs[defName].properties.model
      expect(prop.maxLength).toBe(MODEL_MAX)
    })
  }
})
