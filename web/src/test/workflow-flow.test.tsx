import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, fireEvent, within, cleanup, waitFor } from '@testing-library/react'
import { api, type RunSummaryRow, type WorkflowSpecStep } from '../api'
import { buildFlow, branchHolds, layoutFlow, COMPACT_SIZES, FULL_SIZES, onPath, runStates, whatIf, whatIfPath, edgeLit, takenFromPath } from '../components/workflow/flowModel'
import { FlowModal } from '../components/workflow/FlowModal'
import { WorkflowDetail } from '../components/workflow/WorkflowDetail'
import { libraryEntries } from '../components/workflow/libraryModel'

const step = (id: string, extra: Partial<WorkflowSpecStep> = {}): WorkflowSpecStep => ({
  id, provider: 'kiro_cli', agent: `${id}-agent`, prompt: `Do ${id}.`, next: null, ...extra,
})
const SCHEMA = { type: 'object', properties: { location: { type: 'string' } }, required: ['location'] }
// The user's workflow in format 2: a lookup that decides between Check-DLQ and
// Exception, each of which goes on to step-4.
const STEPS: WorkflowSpecStep[] = [
  step('get', {
    output_schema: SCHEMA,
    next: [
      { when: "steps.get.output.location == 'Failure'", to: 'exception' },
      { else: 'check-dlq' },
    ],
  }),
  step('check-dlq', { next: 'step-4' }),
  step('exception', { params: { confirm: 'yes' }, next: 'step-4' }),
  step('step-4'),
]

// A decision whose `replace` case leads to a step guarded by a number comparison.
const TRIAGE_SCHEMA = {
  type: 'object',
  properties: { route: { type: 'string', enum: ['refund', 'replace'] }, items: { type: 'integer' } },
  required: ['route', 'items'],
}
const TRIAGE: WorkflowSpecStep[] = [
  step('triage', {
    output_schema: TRIAGE_SCHEMA,
    next: [
      { when: "steps.triage.output.route == 'refund'", to: 'refund' },
      { when: "steps.triage.output.route == 'replace'", to: 'replace' },
    ],
  }),
  step('refund', { next: 'notify' }),
  step('replace', { when: 'steps.triage.output.items > 1', next: 'notify' }),
  step('notify'),
]

describe('buildFlow', () => {
  it('reads a case list as a decision, one edge per case, from the deciding step', () => {
    const model = buildFlow(STEPS)
    expect(model.nodes.map(n => (n.kind === 'step' ? n.id : n.key))).toEqual([
      'get', 'd:get', 'check-dlq', 'exception', 'step-4', 'step-4:end',
    ])
    const [d] = model.decisions
    expect(d.stepId).toBe('get')
    expect(d.fields).toEqual(['location'])
    expect(d.cases.map(c => [c.label, c.target])).toEqual([
      ['location is Failure', 'exception'],
      ['otherwise', 'check-dlq'],
    ])
    // The list closes with an Otherwise case, so no answer falls off it.
    expect(d.open).toBe(false)
    expect(model.edges.map(e => `${e.from}>${e.to}`)).toEqual([
      'get>d:get', 'd:get>exception', 'd:get>check-dlq', 'check-dlq>step-4', 'exception>step-4', 'step-4>step-4:end',
    ])
    expect(model.variables.map(v => [v.key, v.choices.map(c => c.label)])).toEqual([
      ['get.location', ['"Failure"', 'anything else']],
    ])
  })

  it('ends the run where a next is empty, and where a case has no target', () => {
    const model = buildFlow([
      step('check', {
        output_schema: SCHEMA,
        next: [{ when: "steps.check.output.location == 'east'", to: 'go' }, { else: null }],
      }),
      step('go'),
    ])
    expect(model.decisions[0].cases.map(c => c.target)).toEqual(['go', null])
    // The Otherwise case ends the run, so the diamond has an end marker of its own.
    expect(model.edges.map(e => `${e.from}>${e.to}`)).toEqual([
      'check>d:check', 'd:check>go', 'd:check>d:check:end', 'go>go:end',
    ])
  })

  it('marks a case list with no Otherwise as open, and ends the run when no case matches', () => {
    const model = buildFlow([
      step('check', {
        output_schema: SCHEMA,
        next: [
          { when: "steps.check.output.location == 'east'", to: 'a' },
          { when: "steps.check.output.location == 'west'", to: 'b' },
        ],
      }),
      step('a', { next: 'b' }),
      step('b'),
    ])
    expect(model.decisions[0].open).toBe(true)
    expect(model.edges.filter(e => e.to === 'd:check:end').map(e => e.label)).toEqual(['no case matches'])
  })

  it('keeps a `when` guard on the step it guards, not as a branch of its own', () => {
    const model = buildFlow([
      step('check', { output_schema: SCHEMA, next: 'fix' }),
      step('fix', { when: "steps.check.output.location == 'Failure'", next: 'done' }),
      step('done'),
    ])
    expect(model.decisions).toEqual([])
    const fix = model.nodes.find(n => n.kind === 'step' && n.id === 'fix')
    expect(fix).toMatchObject({ guardLabel: 'if location is Failure' })
    // A guarded step still passes the run on, so the line is unbroken.
    expect(model.edges.map(e => `${e.from}>${e.to}`)).toEqual(['check>fix', 'fix>done', 'done>done:end'])
    // Its guard is an answer "what if" can try.
    expect(model.variables.map(v => v.key)).toEqual(['check.location'])
  })

  it('offers true and false for a boolean field, and one variable per field read', () => {
    const model = buildFlow([
      step('check', {
        output_schema: { type: 'object', properties: { found: { type: 'boolean' }, n: { type: 'integer' } } },
        next: [{ when: 'steps.check.output.found == true', to: 'a' }, { else: 'b' }],
      }),
      step('a', { when: 'steps.check.output.n == 3', next: 'b' }),
      step('b'),
    ])
    // In the order they are read: step check's own cases, then step a's guard.
    expect(model.variables.map(v => v.key)).toEqual(['check.found', 'check.n'])
    expect(model.variables.find(v => v.field === 'found')?.choices.map(c => c.value)).toEqual(['true', 'false'])
    // A number field offers numbers on both sides of the comparison, not "anything else".
    expect(model.variables.find(v => v.field === 'n')?.choices.map(c => c.value)).toEqual(['3', '4'])
  })

  it('offers a number on each side of every number comparison, written as numbers', () => {
    const numberStep = (op: string, n: number) => buildFlow([
      step('check', { output_schema: { type: 'object', properties: { items: { type: 'integer' } } }, next: 'fix' }),
      step('fix', { when: `steps.check.output.items ${op} ${n}`, next: 'done' }),
      step('done'),
    ]).variables[0].choices
    expect(numberStep('>', 1).map(c => c.label)).toEqual(['1', '2'])
    expect(numberStep('>=', 2).map(c => c.value)).toEqual(['1', '2'])
    expect(numberStep('<', 5).map(c => c.value)).toEqual(['4', '5'])
    expect(numberStep('<=', 5).map(c => c.value)).toEqual(['5', '6'])
    // Each offer makes the comparison hold one way and fail the other.
    for (const [op, n] of [['>', 1], ['>=', 2], ['<', 5], ['<=', 5]] as const) {
      const seen = numberStep(op, n).map(c => branchHolds(op, String(n), c.value))
      expect(seen.sort(), `${op} ${n}`).toEqual([false, true])
    }
  })

  it('reads a number comparison as a number field even without a schema type', () => {
    const model = buildFlow([
      step('check', { next: 'fix' }),
      step('fix', { when: 'steps.check.output.items > 1', next: 'done' }),
      step('done'),
    ])
    expect(model.variables[0].choices.map(c => c.value)).toEqual(['1', '2'])
  })

  it('is empty without a step list', () => {
    expect(buildFlow(undefined).nodes).toEqual([])
    expect(buildFlow(undefined).entry).toBeNull()
  })

  it('leaves out an edge to a step that does not exist', () => {
    const model = buildFlow([step('a', { next: 'gone' })])
    expect(model.edges).toEqual([])
  })
})

describe('whatIf and the path', () => {
  const model = buildFlow(STEPS)

  it('follows the case the tried answer picks, and always the rejoining step', () => {
    expect(whatIf(model, { 'get.location': 'Failure' }))
      .toEqual({ get: 'run', 'check-dlq': 'skip', exception: 'run', 'step-4': 'run' })
    expect(whatIf(model, { 'get.location': null }))
      .toEqual({ get: 'run', 'check-dlq': 'run', exception: 'skip', 'step-4': 'run' })
  })

  it('skips a guarded step whose guard is false, and still passes the run on', () => {
    const guarded = buildFlow([
      step('check', { output_schema: SCHEMA, next: 'fix' }),
      step('fix', { when: "steps.check.output.location == 'Failure'", next: 'done' }),
      step('done'),
    ])
    expect(whatIf(guarded, { 'check.location': 'Failure' })).toEqual({ check: 'run', fix: 'run', done: 'run' })
    expect(whatIf(guarded, { 'check.location': null })).toEqual({ check: 'run', fix: 'skip', done: 'run' })
  })

  it('skips every step after a next that ends the run', () => {
    const stops = buildFlow([step('a'), step('b')])
    expect(whatIf(stops, {})).toEqual({ a: 'run', b: 'skip' })
  })

  it('compares the way the engine does', () => {
    expect(branchHolds('contains', 'stuck', 'STUCK orders')).toBe(true)
    expect(branchHolds('!contains', 'stuck', null)).toBe(true)
    expect(branchHolds('==', 'x', null)).toBe(false)
    expect(branchHolds('>', '1', '2')).toBe(true)
    expect(branchHolds('>', '1', '1')).toBe(false)
    expect(branchHolds('>=', '2', '2')).toBe(true)
    expect(branchHolds('<', '5', '4')).toBe(true)
    expect(branchHolds('<=', '5', '6')).toBe(false)
    expect(branchHolds('>', '1', null)).toBe(false)
  })

  it('lights only the edges between nodes on the path', () => {
    const states = whatIf(model, { 'get.location': 'Failure' })
    const on = onPath(model, states)
    expect([...on].sort()).toEqual(['d:get', 'd:get#0', 'exception', 'get', 'step-4', 'step-4:end'])
    const layout = layoutFlow(model, FULL_SIZES)
    const hot = layout.edges.filter(e => on.has(e.from) && on.has(e.to)).map(e => `${e.from}>${e.to}`)
    expect(hot).toEqual(['get>d:get', 'd:get>exception', 'exception>step-4', 'step-4>step-4:end'])
  })

  it('keeps a step skipped by its guard on the path, so the run goes on through it', () => {
    const triage = buildFlow(TRIAGE)
    const { states, passed } = whatIfPath(triage, { 'triage.route': 'replace', 'triage.items': '1' })
    expect(states).toEqual({ triage: 'run', refund: 'skip', replace: 'skip', notify: 'run' })
    expect([...passed]).toEqual(['replace'])
    const on = onPath(triage, states, passed)
    expect([...on].sort()).toEqual(['d:triage', 'd:triage#1', 'notify', 'notify:end', 'replace', 'triage'])
    // The decision did match a case, so its "no case matches" end is not on the path.
    expect(on.has('d:triage:end')).toBe(false)
    // Without `passed`, as before the fix, the path broke at the diamond.
    expect(onPath(triage, states).has('d:triage:end')).toBe(true)
  })

  // gate gives ok; maybe runs only when ok is true; uses reads maybe's answer.
  const GATE_SCHEMA = { type: 'object', properties: { ok: { type: 'boolean' } } }
  const GO_SCHEMA = { type: 'object', properties: { go: { type: 'boolean' } } }

  it('skips a step whose prompt reads a skipped step, and passes the run on (upstream_skipped)', () => {
    const plain = buildFlow([
      step('gate', { output_schema: GATE_SCHEMA, next: 'maybe' }),
      step('maybe', { when: 'steps.gate.output.ok == true', next: 'uses' }),
      step('uses', { prompt: 'Use {{ steps.maybe.output.note }}.', next: 'after' }),
      step('after'),
    ])
    const skipped = whatIfPath(plain, { 'gate.ok': 'false' })
    expect(skipped.states).toEqual({ gate: 'run', maybe: 'skip', uses: 'skip', after: 'run' })
    expect([...skipped.passed]).toEqual(['maybe', 'uses'])
    expect([...onPath(plain, skipped.states, skipped.passed)].sort()).toEqual(['after', 'after:end', 'gate', 'maybe', 'uses'])
    // When maybe runs, so does uses.
    expect(whatIf(plain, { 'gate.ok': 'true' })).toEqual({ gate: 'run', maybe: 'run', uses: 'run', after: 'run' })
  })

  it('reads every case of an upstream-skipped deciding step as false, so it takes its Otherwise', () => {
    const deciding = buildFlow([
      step('gate', { output_schema: GATE_SCHEMA, next: 'maybe' }),
      step('maybe', { when: 'steps.gate.output.ok == true', next: 'uses' }),
      step('uses', {
        prompt: 'Decide on {{steps.maybe.output.note}}.',
        output_schema: GO_SCHEMA,
        next: [{ when: 'steps.uses.output.go == true', to: 'yes' }, { else: 'no' }],
      }),
      step('yes', { next: null }),
      step('no'),
    ])
    const { states, passed } = whatIfPath(deciding, { 'gate.ok': 'false', 'uses.go': 'true' })
    expect(states).toEqual({ gate: 'run', maybe: 'skip', uses: 'skip', yes: 'skip', no: 'run' })
    expect(passed.has('uses')).toBe(true)
    const on = onPath(deciding, states, passed)
    expect(on.has('d:uses')).toBe(true)
    expect(on.has('no')).toBe(true)
    expect(on.has('yes')).toBe(false)
  })

  it('compares == and != as numbers when both sides are whole numbers', () => {
    expect(branchHolds('==', '007', '7')).toBe(true)
    expect(branchHolds('!=', '007', '7')).toBe(false)
    expect(branchHolds('==', '-0', '0')).toBe(true)
    expect(branchHolds('!=', '-0', '0')).toBe(false)
    expect(branchHolds('==', '7', '8')).toBe(false)
    // Text still compares as text.
    expect(branchHolds('==', 'x7', 'x07')).toBe(false)
    expect(branchHolds('==', '1.0', '1')).toBe(false)
    // The offers for `items == 007` now try it both ways.
    const model = buildFlow([
      step('check', { output_schema: { type: 'object', properties: { items: { type: 'integer' } } }, next: 'fix' }),
      step('fix', { when: 'steps.check.output.items == 007', next: null }),
    ])
    expect(model.variables[0].choices.map(c => whatIf(model, { 'check.items': c.value }).fix)).toEqual(['run', 'skip'])
  })

  describe('a decision whose cases rejoin', () => {
    const VERDICT = { type: 'object', properties: { verdict: { type: 'string', enum: ['pass', 'fail'] } }, required: ['verdict'] }
    // check decides: pass -> report, otherwise -> escalate; report goes on to escalate.
    const REJOIN = buildFlow([
      step('check', { output_schema: VERDICT, next: [{ when: "steps.check.output.verdict == 'pass'", to: 'report' }, { else: 'escalate' }] }),
      step('report', { next: 'escalate' }),
      step('escalate'),
    ])
    const hot = (on: Set<string>) =>
      layoutFlow(REJOIN, FULL_SIZES).edges.filter(e => edgeLit(on, e)).map(e => `${e.from}>${e.to}`)

    it('What if lights only the case it took, though the other case target is on the path', () => {
      const pass = whatIfPath(REJOIN, { 'check.verdict': 'pass' })
      expect(pass.taken).toEqual({ 'd:check': 0 })
      expect(hot(onPath(REJOIN, pass.states, pass.passed, pass.taken)))
        .toEqual(['check>d:check', 'd:check>report', 'report>escalate', 'escalate>escalate:end'])
      const other = whatIfPath(REJOIN, { 'check.verdict': null })
      expect(hot(onPath(REJOIN, other.states, other.passed, other.taken)))
        .toEqual(['check>d:check', 'd:check>escalate', 'escalate>escalate:end'])
    })

    it('Run history reads the taken case as the first case target the run reached', () => {
      const pass = runStates([{ id: 'check', state: 'completed' }, { id: 'report', state: 'completed' }, { id: 'escalate', state: 'completed' }])
      expect(hot(onPath(REJOIN, pass))).toEqual(['check>d:check', 'd:check>report', 'report>escalate', 'escalate>escalate:end'])
      const fail = runStates([{ id: 'check', state: 'completed' }, { id: 'report', state: 'skipped' }, { id: 'escalate', state: 'completed' }])
      expect(hot(onPath(REJOIN, fail))).toEqual(['check>d:check', 'd:check>escalate', 'escalate>escalate:end'])
    })

    it('picks the target first in the file, not the first case, when the cases are listed the other way', () => {
      const flipped = buildFlow([
        step('check', { output_schema: VERDICT, next: [{ when: "steps.check.output.verdict == 'fail'", to: 'escalate' }, { else: 'report' }] }),
        step('report', { next: 'escalate' }),
        step('escalate'),
      ])
      const on = onPath(flipped, runStates([{ id: 'check', state: 'completed' }, { id: 'report', state: 'completed' }, { id: 'escalate', state: 'completed' }]))
      expect(takenFromPath(flipped, on)).toEqual({ 'd:check': 1 })
    })

    it('lights the no case matches end only when no case held', () => {
      const open = buildFlow([
        step('check', { output_schema: SCHEMA, next: [{ when: "steps.check.output.location == 'east'", to: 'a' }] }),
        step('a'),
      ])
      const none = whatIfPath(open, { 'check.location': null })
      const on = onPath(open, none.states, none.passed, none.taken)
      const lit = layoutFlow(open, FULL_SIZES).edges.filter(e => edgeLit(on, e)).map(e => `${e.from}>${e.to}`)
      expect(lit).toEqual(['check>d:check', 'd:check>d:check:end'])
    })
  })

  it("reads a run's step rows as node states", () => {
    expect(runStates([{ id: 'a', state: 'completed' }, { id: 'b', state: 'skipped' }, { id: 'c', state: 'failed' }, { id: 'd', state: 'pending' }]))
      .toEqual({ a: 'run', b: 'skip', c: 'fail', d: 'none' })
  })
})

describe('layoutFlow', () => {
  it('puts every node in its own column by its distance from the first step', () => {
    const layout = layoutFlow(buildFlow(STEPS), FULL_SIZES)
    const xOf = (id: string) => layout.nodes.find(n => n.id === id)!.x
    // get, then the diamond, then the two branches side by side, then step-4.
    expect(xOf('get')).toBeLessThan(layout.diamonds[0].x)
    expect(xOf('check-dlq')).toBe(xOf('exception'))
    expect(layout.diamonds[0].x).toBeLessThan(xOf('check-dlq'))
    expect(xOf('check-dlq')).toBeLessThan(xOf('step-4'))
    // Two branches in one column means two rows, so they do not overlap.
    expect(layout.nodes.find(n => n.id === 'check-dlq')!.y).not.toBe(layout.nodes.find(n => n.id === 'exception')!.y)
    // Every edge runs left to right.
    for (const e of layout.edges) expect(e.x2, `${e.from}>${e.to}`).toBeGreaterThanOrEqual(e.x1)
  })

  it('moves a step a case skips past off the line, so the long edge and the labels stay clear', () => {
    // inspect decides: damaged -> refund -> notify, otherwise straight to notify.
    const model = buildFlow([
      step('inspect', {
        output_schema: { type: 'object', properties: { damaged: { type: 'boolean' } }, required: ['damaged'] },
        next: [{ when: 'steps.inspect.output.damaged == true', to: 'refund' }, { else: 'notify' }],
      }),
      step('refund', { next: 'notify' }),
      step('notify'),
    ])
    for (const sizes of [FULL_SIZES, COMPACT_SIZES]) {
      const layout = layoutFlow(model, sizes)
      const refund = layout.nodes.find(n => n.id === 'refund')!
      const skip = layout.edges.find(e => e.from === 'd:inspect' && e.to === 'notify')!
      // The edge runs past refund's column; refund's box is no longer on that line.
      expect(refund.x).toBeGreaterThan(skip.x1)
      expect(refund.x + refund.w).toBeLessThan(skip.x2)
      const lineY = (skip.y1 + skip.y2) / 2
      expect(lineY < refund.y || lineY > refund.y + refund.h, `line at ${lineY}, refund ${refund.y}..${refund.y + refund.h}`).toBe(true)
      // The two case labels sit at their targets' heights, so they no longer share a spot.
      const toRefund = layout.edges.find(e => e.from === 'd:inspect' && e.to === 'refund')!
      expect(toRefund.y2).not.toBe(skip.y2)
    }
  })

  it('adds no lane when no edge skips a column', () => {
    const layout = layoutFlow(buildFlow(STEPS), FULL_SIZES)
    // get, the diamond, two branches, step-4: two rows at most, as before.
    expect(new Set(layout.nodes.map(n => n.y)).size).toBe(3)
    expect(layout.height).toBe(FULL_SIZES.pad * 2 + FULL_SIZES.rowGap + FULL_SIZES.nodeH)
  })

  it('draws an upgraded `when` workflow as one straight line of guarded steps', () => {
    const layout = layoutFlow(
      buildFlow([
        step('get', { output_schema: SCHEMA, next: 'check-dlq' }),
        step('check-dlq', { when: "steps.get.output.location != 'Failure'", next: 'exception' }),
        step('exception', { when: "steps.get.output.location == 'Failure'", next: 'step-4' }),
        step('step-4'),
      ]),
      FULL_SIZES,
    )
    expect(layout.diamonds).toEqual([])
    const ys = layout.nodes.map(n => n.y)
    expect(new Set(ys).size).toBe(1)
    const xs = layout.nodes.map(n => n.x)
    expect([...xs].sort((a, b) => a - b)).toEqual(xs)
  })
})

const run = (id: string, state: string, startedMsAgo: number): RunSummaryRow => ({
  run_id: id, workflow_name: 'wf', state, tier: 'yaml',
  started_at: new Date(Date.now() - startedMsAgo).toISOString(), finished_at: null, current_step_id: null,
})

describe('FlowModal', () => {
  beforeEach(() => {
    vi.spyOn(api, 'inspectWorkflowRun').mockImplementation(async id => ({
      run_id: id, workflow_name: 'wf', state: 'completed', started_at: '', tier: 'yaml',
      steps: id === 'run-a'
        ? [{ id: 'get', state: 'completed', attempts: 1 }, { id: 'check-dlq', state: 'skipped', attempts: 0 }, { id: 'exception', state: 'completed', attempts: 1 }, { id: 'step-4', state: 'completed', attempts: 1 }]
        : [{ id: 'get', state: 'failed', attempts: 1 }, { id: 'check-dlq', state: 'pending', attempts: 0 }, { id: 'exception', state: 'pending', attempts: 0 }, { id: 'step-4', state: 'pending', attempts: 0 }],
    }))
    vi.spyOn(api, 'getWorkflowRunEvents').mockResolvedValue({ events: [], gaps: [], next_after_seq: null })
  })
  afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
  })

  const open = (onClose = vi.fn(), onOpenRun = vi.fn()) => {
    render(<FlowModal name="wf" kind="yaml" model={buildFlow(STEPS)} runs={[run('run-a', 'completed', 1000), run('run-b', 'failed', 5000)]} onClose={onClose} onOpenRun={onOpenRun} />)
    return { onClose, onOpenRun }
  }

  it('shows which steps would run for the tried value, and switches with the buttons', () => {
    open()
    expect(screen.getByRole('dialog', { name: 'Flow of wf' })).toBeInTheDocument()
    expect(screen.getByTestId('flow-node-exception')).toHaveAttribute('data-state', 'run')
    expect(screen.getByTestId('flow-node-check-dlq')).toHaveAttribute('data-state', 'skip')
    expect(screen.getByTestId('flow-node-exception')).toHaveTextContent('would run')
    // Each case labels its own edge out of the diamond.
    expect(screen.getByTestId('flow-edge-label-d:get-exception')).toHaveTextContent('location is Failure')
    expect(screen.getByTestId('flow-edge-label-d:get-check-dlq')).toHaveTextContent('otherwise')

    fireEvent.click(screen.getByRole('button', { name: 'anything else' }))
    expect(screen.getByTestId('flow-node-exception')).toHaveAttribute('data-state', 'skip')
    expect(screen.getByTestId('flow-node-check-dlq')).toHaveAttribute('data-state', 'run')
    expect(screen.getByTestId('flow-edge-d:get-check-dlq')).toHaveAttribute('data-hot', 'true')
  })

  it("replays a recent run's path, and opens that run", async () => {
    const { onOpenRun } = open()
    fireEvent.click(await screen.findByTestId('flow-run-run-b'))
    await waitFor(() => expect(screen.getByTestId('flow-node-get')).toHaveAttribute('data-state', 'fail'))
    expect(screen.getByTestId('flow-node-exception')).toHaveAttribute('data-state', 'none')
    expect(screen.getByRole('button', { name: 'Run history' })).toHaveAttribute('aria-pressed', 'true')

    fireEvent.click(screen.getByTestId('flow-run-run-a'))
    await waitFor(() => expect(screen.getByTestId('flow-node-exception')).toHaveAttribute('data-state', 'run'))
    fireEvent.click(screen.getByRole('button', { name: /Open this run/ }))
    expect(onOpenRun).toHaveBeenCalledWith('run-a')
  })

  it('shows a step card on hover and keeps it while the step is clicked', () => {
    open()
    fireEvent.mouseEnter(screen.getByTestId('flow-node-exception'))
    const card = screen.getByTestId('flow-card')
    expect(card).toHaveTextContent('exception-agent · kiro_cli')
    expect(card).toHaveTextContent('Reached when get decides location is Failure')
    expect(card).toHaveTextContent('1 param: confirm')
    fireEvent.click(screen.getByTestId('flow-node-exception'))
    fireEvent.mouseLeave(screen.getByTestId('flow-node-exception'))
    expect(screen.getByTestId('flow-card')).toBeInTheDocument()
  })

  it("says a guarded step's condition on its card", () => {
    render(
      <FlowModal
        name="wf"
        kind="yaml"
        model={buildFlow([
          step('check', { output_schema: SCHEMA, next: 'fix' }),
          step('fix', { when: "steps.check.output.location == 'Failure'" }),
        ])}
        runs={[]}
        onClose={() => {}}
        onOpenRun={() => {}}
      />,
    )
    fireEvent.mouseEnter(screen.getByTestId('flow-node-fix'))
    expect(screen.getByTestId('flow-card')).toHaveTextContent('Runs if location is Failure (from check)')
  })

  it('ends a decision path in a "Run ends" box, lit when that case is taken', () => {
    const model = buildFlow([
      step('get', {
        output_schema: SCHEMA,
        next: [{ when: "steps.get.output.location == 'east'", to: 'a' }, { else: null }],
      }),
      step('a'),
    ])
    render(<FlowModal name="wf" kind="yaml" model={model} runs={[]} onClose={() => {}} onOpenRun={() => {}} />)
    expect(screen.getByRole('button', { name: '"east"' })).toHaveAttribute('aria-pressed', 'true')
    const box = screen.getByTestId('flow-end-d:get')
    expect(box).toHaveTextContent('Run ends')
    expect(box).not.toHaveAttribute('data-hot')
    fireEvent.click(screen.getByRole('button', { name: 'anything else' }))
    expect(screen.getByTestId('flow-end-d:get')).toHaveAttribute('data-hot', 'true')
    expect(screen.getByTestId('flow-node-a')).toHaveAttribute('data-state', 'skip')
  })

  it('closes on Escape, the close button and the backdrop', () => {
    const { onClose } = open()
    fireEvent.keyDown(window, { key: 'Escape' })
    fireEvent.click(screen.getByRole('button', { name: 'Close flow' }))
    fireEvent.click(screen.getByTestId('flow-backdrop'))
    expect(onClose).toHaveBeenCalledTimes(3)
  })

  it('stacks above the Workflows message bar', () => {
    render(<FlowModal name="wf" kind="yaml" model={buildFlow(STEPS)} runs={[]} onClose={() => {}} onOpenRun={() => {}} />)
    // The bar is z-[55], over the other dialogs; this one covers it.
    expect(screen.getByRole('dialog', { name: 'Flow of wf' }).className).toContain('z-[60]')
  })
})

describe('FlowModal on a decision into a guarded step', () => {
  const skippedEvent = (seq: number, stepId: string, reason: string) => ({
    run_id: 'run-t', seq, event_type: 'step.skipped', event_schema_version: 1, ts: '', step_id: stepId, state: 'skipped', reason,
  })
  const inspection = (replaceState: string, notifyState = 'completed') => ({
    run_id: 'run-t', workflow_name: 'wf', state: 'completed', started_at: '', tier: 'yaml',
    steps: [
      { id: 'triage', state: 'completed', attempts: 1 },
      { id: 'refund', state: 'skipped', attempts: 0 },
      { id: 'replace', state: replaceState, attempts: replaceState === 'completed' ? 1 : 0 },
      { id: 'notify', state: notifyState, attempts: notifyState === 'completed' ? 1 : 0 },
    ],
  })
  afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
  })

  const openTriage = () =>
    render(<FlowModal name="wf" kind="yaml" model={buildFlow(TRIAGE)} runs={[run('run-t', 'completed', 1000)]} onClose={() => {}} onOpenRun={() => {}} />)

  it('What if: the replace case stays lit when replace is skipped by its guard, and runs on 2', () => {
    vi.spyOn(api, 'inspectWorkflowRun').mockImplementation(() => new Promise(() => {}))
    openTriage()
    const items = screen.getByRole('group', { name: 'Try a value for items' })
    // The number field offers numbers, unquoted, on each side of `> 1`.
    expect(within(items).getAllByRole('button').map(b => b.textContent)).toEqual(['1', '2'])
    fireEvent.click(screen.getByRole('button', { name: '"replace"' }))

    expect(screen.getByTestId('flow-node-replace')).toHaveAttribute('data-state', 'skip')
    expect(screen.getByTestId('flow-edge-d:triage-replace')).toHaveAttribute('data-hot', 'true')
    expect(screen.getByTestId('flow-edge-replace-notify')).toHaveAttribute('data-hot', 'true')
    expect(screen.getByTestId('flow-end-d:triage')).not.toHaveAttribute('data-hot')

    fireEvent.click(within(items).getByRole('button', { name: '2' }))
    expect(screen.getByTestId('flow-node-replace')).toHaveAttribute('data-state', 'run')
    expect(screen.getByTestId('flow-node-notify')).toHaveAttribute('data-state', 'run')
  })

  it("Run history: a step its guard skipped stays on the run's path", async () => {
    vi.spyOn(api, 'inspectWorkflowRun').mockResolvedValue(inspection('skipped'))
    vi.spyOn(api, 'getWorkflowRunEvents').mockResolvedValue({
      events: [skippedEvent(4, 'refund', 'not_on_path'), skippedEvent(5, 'replace', 'condition_false')],
      gaps: [],
      next_after_seq: null,
    })
    openTriage()
    fireEvent.click(await screen.findByTestId('flow-run-run-t'))
    await waitFor(() => expect(screen.getByTestId('flow-edge-d:triage-replace')).toHaveAttribute('data-hot', 'true'))
    expect(screen.getByTestId('flow-node-replace')).toHaveAttribute('data-state', 'skip')
    expect(screen.getByTestId('flow-edge-replace-notify')).toHaveAttribute('data-hot', 'true')
    expect(screen.getByTestId('flow-edge-d:triage-refund')).not.toHaveAttribute('data-hot')
    expect(screen.getByTestId('flow-end-d:triage')).not.toHaveAttribute('data-hot')
  })

  it('Run history: reads every event page, and leaves a step another path skipped off the path', async () => {
    vi.spyOn(api, 'inspectWorkflowRun').mockResolvedValue(inspection('skipped', 'skipped'))
    const pages = vi.spyOn(api, 'getWorkflowRunEvents')
      .mockResolvedValueOnce({ events: [skippedEvent(4, 'refund', 'not_on_path')], gaps: [], next_after_seq: 4 })
      .mockResolvedValueOnce({ events: [skippedEvent(5, 'replace', 'not_on_path')], gaps: [], next_after_seq: null })
    openTriage()
    fireEvent.click(await screen.findByTestId('flow-run-run-t'))
    await waitFor(() => expect(pages).toHaveBeenCalledTimes(2))
    expect(pages).toHaveBeenLastCalledWith('run-t', 4)
    expect(screen.getByTestId('flow-edge-d:triage-replace')).not.toHaveAttribute('data-hot')
    expect(screen.getByTestId('flow-end-d:triage')).toHaveAttribute('data-hot', 'true')
  })

  it('Run history: draws the run without the guard skips when its events cannot be read', async () => {
    vi.spyOn(api, 'inspectWorkflowRun').mockResolvedValue(inspection('skipped'))
    vi.spyOn(api, 'getWorkflowRunEvents').mockRejectedValue(new Error('offline'))
    openTriage()
    fireEvent.click(await screen.findByTestId('flow-run-run-t'))
    await waitFor(() => expect(screen.getByTestId('flow-node-notify')).toHaveAttribute('data-state', 'run'))
    expect(screen.getByTestId('flow-node-replace')).toHaveAttribute('data-state', 'skip')
  })
})

describe('the flow from the workflow page', () => {
  afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
  })

  it('opens from the preview and from F, and closes back to the page', async () => {
    vi.spyOn(api, 'getWorkflowSpec').mockResolvedValue({ name: 'wf', version: 2, steps: STEPS })
    vi.spyOn(api, 'listWorkflows').mockResolvedValue([])
    vi.spyOn(api, 'inspectWorkflowRun').mockImplementation(() => new Promise(() => {}))
    const def = { name: 'wf', source_path: '/wf/wf.yaml', mode: 'sequential', step_count: 4, description: '', indexed_at: '', format_version: 2 }
    const [entry] = libraryEntries([def], [])
    render(<WorkflowDetail entry={entry} reloadKey={0} onEdit={() => {}} onDeleted={() => {}} onOpenRun={() => {}} />)

    fireEvent.click(await screen.findByRole('button', { name: /Open flow/ }))
    const dialog = screen.getByRole('dialog', { name: 'Flow of wf' })
    expect(within(dialog).getByTestId('flow-decision-get')).toBeInTheDocument()
    expect(within(dialog).getByTestId('flow-decision-get')).toHaveTextContent('location')
    fireEvent.click(within(dialog).getByRole('button', { name: 'Close flow' }))
    expect(screen.queryByRole('dialog')).toBeNull()

    fireEvent.keyDown(document.body, { key: 'f' })
    expect(screen.getByRole('dialog', { name: 'Flow of wf' })).toBeInTheDocument()
    // History is off when the workflow has no runs.
    expect(screen.getByRole('button', { name: 'Run history' })).toBeDisabled()
  })
})
