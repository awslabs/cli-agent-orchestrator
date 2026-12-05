// Format 2 of a YAML workflow in the builder: the `version` and `next` it
// writes (toYaml), reads back (fromSpec, readNext) and checks
// (validateBuilder), the targets that follow a renamed or removed step
// (followRenames, appendStep, dropStep), the graph the flow draws from `next`
// (buildFlow), and the "Then" control in a step card.
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { useState } from 'react'
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { api } from '../api'
import type { ProviderInfo, WorkflowSpec, WorkflowSpecStep } from '../api'
import { useStore } from '../store'
import { StepEditor } from '../components/workflow/StepEditor'
import { FlowDiagram } from '../components/workflow/FlowDiagram'
import { buildFlow } from '../components/workflow/flowModel'
import {
  FORMAT_VERSION,
  appendStep,
  applyStepPatch,
  dropStep,
  errorsUnder,
  followRenames,
  fromSpec,
  namesAt,
  newStep,
  nextLabel,
  readNext,
  toYaml,
  validateBuilder,
  type AnswerField,
  type BuilderNext,
  type BuilderStep,
  type BuilderWorkflow,
  type ReturnedName,
} from '../components/workflow/workflowYaml'

const PROVIDERS: ProviderInfo[] = [{ name: 'claude_code', binary: 'claude', installed: true }]

const field = (name: string, type: AnswerField['type'] = 'string', allowed = ''): AnswerField => ({ name, type, allowed })
const step = (id: string, over: Partial<BuilderStep> = {}): BuilderStep => ({
  ...newStep(id),
  provider: 'claude_code',
  agent: `${id}-agent`,
  prompt: `Do ${id}.`,
  ...over,
})
const workflow = (steps: BuilderStep[]): BuilderWorkflow => ({ name: 'wf', description: '', inputs: [], steps })

const specStep = (id: string, over: Partial<WorkflowSpecStep> = {}): WorkflowSpecStep => ({
  id, provider: 'claude_code', agent: `${id}-agent`, prompt: `Do ${id}.`, call: null, params: null, retries: null,
  on_failure: null, engine: null, output_schema: null, when: null, next: null, until: null, max_iterations: null,
  on_stall: null, on_no_progress: null, ...over,
})
const spec = (steps: WorkflowSpecStep[]): WorkflowSpec =>
  ({ version: 2, name: 'wf', description: '', mode: 'sequential', inputs: {}, steps, path: '/wf/wf.yaml' })

// check decides on its own verdict: a pass reports, a fail escalates, anything
// else ends the run.
const DECIDE: BuilderWorkflow = workflow([
  step('check', {
    answer: [field('verdict', 'string', 'pass, fail')],
    next: {
      kind: 'decide',
      cases: [
        { condition: { stepId: 'check', field: 'verdict', op: '==', value: 'pass' }, to: 'report' },
        { condition: { stepId: 'check', field: 'verdict', op: '==', value: 'fail' }, to: 'escalate' },
        { condition: null, to: '' },
      ],
    },
  }),
  step('report', { next: { kind: 'step', to: 'escalate' } }),
  step('escalate'),
])

beforeEach(() => {
  localStorage.clear()
  useStore.setState({ snackbar: null, navLockCount: 0 })
})
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

describe('toYaml writes version and every next', () => {
  it('puts version first and writes a step target, an empty next and a case list', () => {
    expect(toYaml(DECIDE)).toBe(
      [
        '"version": 2',
        '"name": "wf"',
        '"description": ""',
        '"mode": "sequential"',
        '"inputs": {}',
        '"steps":',
        '  - "id": "check"',
        '    "provider": "claude_code"',
        '    "agent": "check-agent"',
        '    "call": "handoff"',
        '    "prompt": "Do check."',
        '    "output_schema":',
        '      "type": "object"',
        '      "properties":',
        '        "verdict":',
        '          "type": "string"',
        '          "enum": ["pass", "fail"]',
        '      "required": ["verdict"]',
        '    "next":',
        `      - "when": "steps.check.output.verdict == 'pass'"`,
        '        "to": "report"',
        `      - "when": "steps.check.output.verdict == 'fail'"`,
        '        "to": "escalate"',
        '      - "else":',
        '  - "id": "report"',
        '    "provider": "claude_code"',
        '    "agent": "report-agent"',
        '    "call": "handoff"',
        '    "prompt": "Do report."',
        '    "next": "escalate"',
        '  - "id": "escalate"',
        '    "provider": "claude_code"',
        '    "agent": "escalate-agent"',
        '    "call": "handoff"',
        '    "prompt": "Do escalate."',
        '    "next":',
        '',
      ].join('\n'),
    )
  })

  it('writes version as the format the server reads', () => {
    expect(FORMAT_VERSION).toBe(2)
    expect(toYaml(workflow([step('a')])).split('\n')[0]).toBe(`"version": ${FORMAT_VERSION}`)
  })

  it('writes an Otherwise case that goes to a step, and a case that ends the run', () => {
    const out = toYaml(workflow([
      step('a', {
        answer: [field('v')],
        next: {
          kind: 'decide',
          cases: [
            { condition: { stepId: 'a', field: 'v', op: 'contains', value: 'stuck' }, to: '' },
            { condition: null, to: 'b' },
          ],
        },
      }),
      step('b'),
    ]))
    expect(out).toContain(`      - "when": "steps.a.output.v contains 'stuck'"\n        "to":\n`)
    expect(out).toContain('      - "else": "b"\n')
  })

  it('types a case value by the answer the deciding step itself returns', () => {
    const out = toYaml(workflow([
      step('a', {
        answer: [field('n', 'integer'), field('ok', 'boolean')],
        next: {
          kind: 'decide',
          cases: [
            { condition: { stepId: 'a', field: 'n', op: '==', value: ' 3 ' }, to: 'b' },
            { condition: { stepId: 'a', field: 'ok', op: '!=', value: 'true' }, to: 'b' },
            { condition: null, to: 'b' },
          ],
        },
      }),
      step('b'),
    ]))
    expect(out).toContain('"when": "steps.a.output.n == 3"')
    expect(out).toContain('"when": "steps.a.output.ok != true"')
  })
})

describe('readNext and fromSpec', () => {
  it('reads a step id, an absent or empty next, and a case list', () => {
    expect(readNext('later')).toEqual({ kind: 'step', to: 'later' })
    expect(readNext(null)).toEqual({ kind: 'end' })
    expect(readNext(undefined)).toEqual({ kind: 'end' })
    expect(readNext('')).toEqual({ kind: 'end' })
    expect(readNext([
      { when: "steps.a.output.v == 'x'", to: 'b', else: null },
      { when: null, to: null, else: 'c' },
    ])).toEqual({
      kind: 'decide',
      cases: [
        { condition: { stepId: 'a', field: 'v', op: '==', value: 'x' }, to: 'b' },
        { condition: null, to: 'c' },
      ],
    })
    // A case with no target ends the run.
    expect(readNext([{ when: "steps.a.output.v == 'x'", to: null }])).toEqual({
      kind: 'decide',
      cases: [{ condition: { stepId: 'a', field: 'v', op: '==', value: 'x' }, to: '' }],
    })
  })

  it.each([
    ['an empty list', []],
    ['a case whose when is not one comparison', [{ when: "steps.a.output.v == 'x' and true", to: 'b' }]],
    ['a case key it does not know', [{ when: "steps.a.output.v == 'x'", to: 'b', goto: 'c' }]],
    ['a when case that also writes else', [{ when: "steps.a.output.v == 'x'", to: 'b', else: 'c' }]],
    ['an else case that also writes to', [{ when: null, to: 'b', else: 'c' }]],
    ['an else case that is not last', [{ else: 'c' }, { when: "steps.a.output.v == 'x'", to: 'b' }]],
    ['a case that is not a mapping', ['b']],
    ['a target that is not text', [{ when: "steps.a.output.v == 'x'", to: 3 }]],
  ])('does not read %s', (_why, raw) => {
    expect(readNext(raw)).toBeNull()
  })

  it('loads a stored decision into the form and writes the same file back', () => {
    const loaded = fromSpec(
      spec([
        specStep('check', {
          output_schema: { type: 'object', properties: { verdict: { type: 'string', enum: ['pass', 'fail'] } }, required: ['verdict'] },
          next: [
            { when: "steps.check.output.verdict == 'pass'", to: 'report', else: null },
            { when: "steps.check.output.verdict == 'fail'", to: 'escalate', else: null },
            { when: null, to: null, else: null },
          ],
        }),
        specStep('report', { next: 'escalate' }),
        specStep('escalate', { next: null }),
      ]),
    )
    expect(loaded.ok).toBe(true)
    if (!loaded.ok) return
    expect(loaded.workflow.steps.map(s => s.next)).toEqual(DECIDE.steps.map(s => s.next))
    expect(toYaml(loaded.workflow)).toBe(toYaml(DECIDE))
  })

  it('refuses a next it cannot show, naming the step, rather than dropping it', () => {
    const result = fromSpec(
      spec([specStep('a', { next: [{ when: 'steps.a.output.v > 3 and steps.a.output.v < 9', to: 'b' }] }), specStep('b')]),
    )
    expect(result).toEqual({ ok: false, blocking: ["step 'a': next"] })
  })
})

describe('validateBuilder: next', () => {
  const errorsOf = (steps: BuilderStep[], i: number) => errorsUnder(validateBuilder(workflow(steps)), `steps.${i}`)

  it('passes a decision on the deciding step’s own answer', () => {
    expect(validateBuilder(DECIDE)).toEqual({})
  })

  it('needs a target that exists and is below this step', () => {
    expect(errorsOf([step('a', { next: { kind: 'step', to: '' } }), step('b')], 0).next).toBe('Pick a step, or end the run.')
    expect(errorsOf([step('a', { next: { kind: 'step', to: 'gone' } }), step('b')], 0).next).toBe('No step has this id. Pick another.')
    expect(errorsOf([step('a'), step('b', { next: { kind: 'step', to: 'a' } })], 1).next).toBe('Pick a step below this one.')
    expect(errorsOf([step('a', { next: { kind: 'step', to: 'b' } }), step('b')], 0).next).toBeUndefined()
    // Ending the run is always allowed.
    expect(errorsOf([step('a'), step('b')], 0).next).toBeUndefined()
  })

  it('checks each case: its comparison, its target and where Otherwise sits', () => {
    const errors = errorsOf(
      [
        step('a', {
          answer: [field('v', 'string', 'x, y')],
          next: {
            kind: 'decide',
            cases: [
              { condition: null, to: 'b' },
              { condition: { stepId: 'a', field: 'v', op: '==', value: 'zzz' }, to: 'gone' },
              { condition: { stepId: 'a', field: 'nope', op: '==', value: 'x' }, to: 'b' },
            ],
          },
        }),
        step('b'),
      ],
      0,
    )
    expect(errors['next.0.field']).toBe('Otherwise must be the last case.')
    expect(errors['next.1.value']).toBe('Use one of: x, y.')
    expect(errors['next.1.to']).toBe('No step has this id. Pick another.')
    expect(errors['next.2.field']).toBe('Nothing this step can read returns this name. Pick another.')
  })

  it('refuses a step that both decides and has a Run this step condition', () => {
    const errors = errorsOf(
      [
        step('a', { answer: [field('v')] }),
        step('b', {
          condition: { stepId: 'a', field: 'v', op: '==', value: 'x' },
          next: { kind: 'decide', cases: [{ condition: null, to: 'c' }] },
        }),
        step('c'),
      ],
      1,
    )
    expect(errors.next).toBe('A step that decides cannot also have a "Run this step" condition.')
  })

  it('offers the deciding step’s own answer to a case, but not to a when', () => {
    const steps = [step('a', { answer: [field('x')] }), step('b', { answer: [field('y')] })]
    expect(namesAt(steps, 1).map((n: ReturnedName) => `${n.stepId}.${n.field.name}`)).toEqual(['a.x', 'b.y'])
    expect(namesAt(steps, 0).map((n: ReturnedName) => `${n.stepId}.${n.field.name}`)).toEqual(['a.x'])
  })
})

describe('appendStep, dropStep and followRenames', () => {
  it('points the last step at a newly added one, which ends the run', () => {
    const steps = appendStep([step('step-1')])
    expect(steps.map(s => s.id)).toEqual(['step-1', 'step-2'])
    expect(steps[0].next).toEqual({ kind: 'step', to: 'step-2' })
    expect(steps[1].next).toEqual({ kind: 'end' })
  })

  it('leaves a deciding last step alone, since its cases already say where the run goes', () => {
    const deciding = DECIDE.steps[0]
    expect(appendStep([deciding])[0].next).toBe(deciding.next)
  })

  it('bridges what pointed at a removed step to where that step went', () => {
    const steps = dropStep(
      [step('a', { next: { kind: 'step', to: 'b' } }), step('b', { next: { kind: 'step', to: 'c' } }), step('c')],
      1,
    )
    expect(steps.map(s => s.id)).toEqual(['a', 'c'])
    expect(steps[0].next).toEqual({ kind: 'step', to: 'c' })
  })

  it('ends the run where a removed step decided, and clears a case that named it', () => {
    // DECIDE's first step decides, so there is nothing to bridge to.
    const steps = dropStep([step('a', { next: { kind: 'step', to: 'check' } }), DECIDE.steps[0]], 1)
    expect(steps[0].next).toEqual({ kind: 'end' })
    const cases = dropStep(
      [DECIDE.steps[0], step('report', { next: { kind: 'step', to: 'escalate' } }), step('escalate')],
      1,
    )
    expect(cases[0].next).toEqual({
      kind: 'decide',
      cases: [
        { condition: { stepId: 'check', field: 'verdict', op: '==', value: 'pass' }, to: 'escalate' },
        { condition: { stepId: 'check', field: 'verdict', op: '==', value: 'fail' }, to: 'escalate' },
        { condition: null, to: '' },
      ],
    })
  })

  it('carries a step target, a case target and a case comparison through a rename', () => {
    const before = step('report')
    const after = { ...before, id: 'write-report' }
    const steps = followRenames([DECIDE.steps[0], after, DECIDE.steps[2]], before, after)
    expect(steps[0].next).toMatchObject({ cases: [{ to: 'write-report' }, { to: 'escalate' }, { to: '' }] })

    const check = DECIDE.steps[0]
    const renamed = { ...check, id: 'dlq-check' }
    const moved = followRenames([renamed, DECIDE.steps[1], DECIDE.steps[2]], check, renamed)
    expect(moved[0].next).toMatchObject({
      cases: [
        { condition: { stepId: 'dlq-check', field: 'verdict' } },
        { condition: { stepId: 'dlq-check', field: 'verdict' } },
        { condition: null },
      ],
    })

    const plain = step('escalate')
    const toPlain = { ...plain, id: 'page-oncall' }
    expect(followRenames([DECIDE.steps[1], toPlain], plain, toPlain)[0].next).toEqual({ kind: 'step', to: 'page-oncall' })
  })

  it('keeps a target as it is when a step id is cleared, so the form asks for it', () => {
    const before = step('escalate')
    const after = { ...before, id: '' }
    expect(followRenames([DECIDE.steps[1], after], before, after)[0].next).toEqual({ kind: 'step', to: 'escalate' })
  })

  it('words where a step sends the run', () => {
    expect(nextLabel({ kind: 'end' })).toBe('then the run ends')
    expect(nextLabel({ kind: 'step', to: 'b' })).toBe('then b')
    expect(nextLabel({ kind: 'step', to: '' })).toBe('then nowhere yet')
    expect(nextLabel(DECIDE.steps[0].next)).toBe('decides between 3 paths')
  })
})

describe('the flow a decision draws', () => {
  it('renders a diamond for the deciding step, with one labelled edge per case', () => {
    const steps: WorkflowSpecStep[] = [
      specStep('check', {
        output_schema: { type: 'object', properties: { verdict: { type: 'string' } }, required: ['verdict'] },
        next: [
          { when: "steps.check.output.verdict == 'pass'", to: 'report' },
          { else: 'escalate' },
        ],
      }),
      specStep('report', { next: 'escalate' }),
      specStep('escalate'),
    ]
    render(<FlowDiagram model={buildFlow(steps)} />)
    expect(screen.getByTestId('flow-decision-check')).toHaveTextContent('verdict')
    expect(screen.getByTestId('flow-edge-check-d:check')).toBeInTheDocument()
    expect(screen.getByTestId('flow-edge-label-d:check-report')).toHaveTextContent('verdict is pass')
    expect(screen.getByTestId('flow-edge-label-d:check-escalate')).toHaveTextContent('otherwise')
    expect(screen.getByTestId('flow-end-escalate')).toHaveTextContent('Run ends')
  })
})

// A host for StepEditor with the steps below it and the names it may read.
function Harness({ initial, below, readable }: { initial: BuilderStep; below: string[]; readable: ReturnedName[] }) {
  const [current, setCurrent] = useState<BuilderStep>(initial)
  return (
    <>
      <StepEditor
        step={current}
        index={0}
        providers={PROVIDERS}
        earlier={[]}
        readable={readable}
        below={below}
        onChange={patch => setCurrent(s => applyStepPatch(s, patch))}
      />
      <pre data-testid="state">{JSON.stringify(current)}</pre>
    </>
  )
}
const state = (): BuilderStep => JSON.parse(screen.getByTestId('state').textContent as string)
const next = (): BuilderNext => state().next

describe('the Then control', () => {
  const READABLE: ReturnedName[] = [{ stepId: 'check', field: field('verdict', 'string', 'pass, fail') }]

  it('ends the run by default, and goes to a step below when asked', () => {
    render(<Harness initial={step('check')} below={['report', 'escalate']} readable={READABLE} />)
    expect(screen.getByLabelText('What happens after step 1')).toHaveValue('end')
    expect(screen.getByTestId('step-1-then-hint')).toHaveTextContent('The run ends after this step.')

    fireEvent.change(screen.getByLabelText('What happens after step 1'), { target: { value: 'step' } })
    // It starts on the step just below, the common case.
    expect(next()).toEqual({ kind: 'step', to: 'report' })
    const goes = screen.getByLabelText('Step 1 goes to')
    expect(within(goes).getAllByRole('option').map(o => o.textContent)).toEqual(['Pick a step', 'report', 'escalate'])
    fireEvent.change(goes, { target: { value: 'escalate' } })
    expect(next()).toEqual({ kind: 'step', to: 'escalate' })
  })

  it('cannot go to a step, or decide, when nothing comes after it', () => {
    render(<Harness initial={step('only')} below={[]} readable={[]} />)
    expect(screen.getByRole('option', { name: 'Go to a step' })).toBeDisabled()
    expect(screen.getByRole('option', { name: 'Decide' })).toBeDisabled()
    expect(screen.getByTestId('step-1-then-hint')).toHaveTextContent('The run ends after this step.')
  })

  it('starts a decision with one case and an Otherwise, reading this step’s own answer', () => {
    render(<Harness initial={step('check', { answer: [field('verdict', 'string', 'pass, fail')] })} below={['report', 'escalate']} readable={READABLE} />)
    fireEvent.change(screen.getByLabelText('What happens after step 1'), { target: { value: 'decide' } })
    expect(next()).toEqual({
      kind: 'decide',
      cases: [
        { condition: { stepId: 'check', field: 'verdict', op: '==', value: 'pass' }, to: 'report' },
        { condition: null, to: 'escalate' },
      ],
    })
    expect(screen.getByTestId('step-1-then-hint')).toHaveTextContent('The first case that holds wins, so the order matters.')
    expect(screen.getByLabelText('What step 1 case 1 checks')).toHaveValue('check.verdict')
    // The allowed values come as a list, as they do for Run this step.
    expect(screen.getByLabelText('Value step 1 case 1 compares with').tagName).toBe('SELECT')
  })

  it('adds a case before Otherwise, edits it, and removes it', () => {
    render(<Harness initial={step('check', { answer: [field('verdict', 'string', 'pass, fail')] })} below={['report', 'escalate']} readable={READABLE} />)
    fireEvent.change(screen.getByLabelText('What happens after step 1'), { target: { value: 'decide' } })
    fireEvent.click(screen.getByRole('button', { name: /Add case/ }))
    expect(screen.getByTestId('step-1-case-2')).toBeInTheDocument()
    expect(screen.getByTestId('step-1-otherwise')).toBeInTheDocument()

    fireEvent.change(screen.getByLabelText('Value step 1 case 2 compares with'), { target: { value: 'fail' } })
    fireEvent.change(screen.getByLabelText('Step 1 case 2 goes to'), { target: { value: 'escalate' } })
    fireEvent.change(screen.getByLabelText('Step 1 otherwise goes to'), { target: { value: '' } })
    expect(next()).toEqual({
      kind: 'decide',
      cases: [
        { condition: { stepId: 'check', field: 'verdict', op: '==', value: 'pass' }, to: 'report' },
        { condition: { stepId: 'check', field: 'verdict', op: '==', value: 'fail' }, to: 'escalate' },
        { condition: null, to: '' },
      ],
    })

    fireEvent.click(screen.getByRole('button', { name: 'Remove step 1 case 2' }))
    expect(screen.queryByTestId('step-1-case-2')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Remove step 1 otherwise' }))
    expect(screen.queryByTestId('step-1-otherwise')).toBeNull()
    expect(screen.getByRole('button', { name: /Add Otherwise/ })).toBeInTheDocument()
  })

  it('shows the error next to the case it belongs to', () => {
    const steps = [
      step('check', {
        answer: [field('verdict', 'string', 'pass, fail')],
        next: { kind: 'decide', cases: [{ condition: { stepId: 'check', field: 'verdict', op: '==', value: 'maybe' }, to: 'gone' }] },
      }),
      step('report'),
    ]
    render(
      <StepEditor
        step={steps[0]}
        index={0}
        errors={errorsUnder(validateBuilder(workflow(steps)), 'steps.0')}
        providers={PROVIDERS}
        readable={namesAt(steps, 0)}
        below={['report']}
        onChange={() => {}}
      />,
    )
    const row = screen.getByTestId('step-1-case-1')
    expect(within(row).getByText('Use one of: pass, fail.')).toBeInTheDocument()
    expect(within(row).getByText('No step has this id. Pick another.')).toBeInTheDocument()
  })
})

describe('the builder writes next as the steps change', () => {
  beforeEach(() => {
    vi.spyOn(api, 'listProviders').mockResolvedValue(PROVIDERS)
    vi.spyOn(api, 'listWorkflows').mockResolvedValue([])
    vi.spyOn(api, 'listWorkflowRuns').mockResolvedValue([])
  })

  it('wires each added step to the one above it, and bridges a removed step', async () => {
    const { WorkflowBuilder } = await import('../components/workflow/WorkflowBuilder')
    render(<WorkflowBuilder mode="create" onClose={() => {}} onSaved={() => {}} />)
    // Let the provider and run-list reads land before the form is driven.
    await act(async () => { await new Promise(r => setTimeout(r, 0)) })
    const yaml = () => (screen.getByLabelText('Workflow YAML') as HTMLTextAreaElement).value
    expect(yaml()).toContain('"id": "step-1"')
    expect(yaml()).toContain('    "next":\n')

    fireEvent.click(screen.getByRole('button', { name: /Add step/ }))
    expect(yaml()).toContain('    "next": "step-2"')
    fireEvent.click(screen.getByRole('button', { name: /Add step/ }))
    expect(yaml()).toContain('    "next": "step-3"')
    // Step 1 still goes to step 2, and step 3 ends the run.
    expect(yaml().indexOf('"next": "step-2"')).toBeLessThan(yaml().indexOf('"next": "step-3"'))

    fireEvent.click(screen.getByRole('button', { name: 'Remove step 2' }))
    expect(yaml()).not.toContain('"step-2"')
    expect(yaml()).toContain('    "next": "step-3"')
  })
})
