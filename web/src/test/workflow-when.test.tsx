// The builder's answer format and "Run this step": the output_schema and `when`
// it writes (toYaml), reads back (fromSpec, readAnswer, readCondition) and checks
// (validateBuilder), conditions that follow a renamed step or field
// (followRenames), and the controls in the step cards.
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { useState } from 'react'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { api } from '../api'
import type { ProfileSearchResult, ProviderInfo, WorkflowSpec, WorkflowSpecStep } from '../api'
import { useStore } from '../store'
import { StepEditor } from '../components/workflow/StepEditor'
import { WorkflowBuilder } from '../components/workflow/WorkflowBuilder'
import {
  applyStepPatch,
  conditionText,
  errorsUnder,
  exampleAnswer,
  followRenames,
  fromSpec,
  namesBefore,
  newStep,
  readAnswer,
  readCondition,
  toYaml,
  validateBuilder,
  type AnswerField,
  type BuilderCondition,
  type BuilderStep,
  type BuilderWorkflow,
  type ReturnedName,
} from '../components/workflow/workflowYaml'

const PROVIDERS: ProviderInfo[] = [{ name: 'claude_code', binary: 'claude', installed: true }]

function result(name: string): ProfileSearchResult {
  return { name, description: '', capabilities: [], tags: [], role: '', source: 'local', coverage: 1, score: 1 }
}

const field = (name: string, type: AnswerField['type'] = 'string', allowed = ''): AnswerField => ({ name, type, allowed })
const when = (stepId: string, name: string, op: BuilderCondition['op'] = '==', value = ''): BuilderCondition => ({
  stepId,
  field: name,
  op,
  value,
})
const step = (id: string, over: Partial<BuilderStep> = {}): BuilderStep => ({
  ...newStep(id),
  provider: 'claude_code',
  agent: `${id}-agent`,
  prompt: `Do ${id}.`,
  ...over,
})
const workflow = (steps: BuilderStep[]): BuilderWorkflow => ({ name: 'wf', description: '', inputs: [], steps })

// check returns a verdict and a count, then goes to report; report runs only on a pass.
const BRANCH: BuilderWorkflow = workflow([
  step('check', {
    answer: [field('verdict', 'string', 'pass, fail'), field('stuck_count', 'integer'), field('ok', 'boolean')],
    next: { kind: 'step', to: 'report' },
  }),
  step('report', { condition: when('check', 'verdict', '==', 'pass') }),
])

beforeEach(() => {
  localStorage.clear()
  useStore.setState({ snackbar: null, navLockCount: 0 })
})

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

describe('toYaml with an answer format and a condition', () => {
  it('writes when after the id, and output_schema after the prompt, listing every field as required', () => {
    expect(toYaml(BRANCH)).toBe(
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
        '        "stuck_count":',
        '          "type": "integer"',
        '        "ok":',
        '          "type": "boolean"',
        '      "required": ["verdict", "stuck_count", "ok"]',
        '    "next": "report"',
        '  - "id": "report"',
        `    "when": "steps.check.output.verdict == 'pass'"`,
        '    "provider": "claude_code"',
        '    "agent": "report-agent"',
        '    "call": "handoff"',
        '    "prompt": "Do report."',
        '    "next":',
        '',
      ].join('\n'),
    )
  })

  it('writes whole-number allowed values bare', () => {
    const wf = workflow([step('a', { answer: [field('n', 'integer', '1, +2, 30')] })])
    expect(toYaml(wf)).toContain('"enum": [1, 2, 30]')
  })

  it('quotes a text value with single quotes, or double quotes when it holds one', () => {
    expect(conditionText(when('a', 'r', '==', 'pass'), 'string')).toBe("steps.a.output.r == 'pass'")
    expect(conditionText(when('a', 'r', '!=', "it's"), 'string')).toBe(`steps.a.output.r != "it's"`)
    expect(conditionText(when('a', 'r', 'contains', 'stuck'), 'string')).toBe("steps.a.output.r contains 'stuck'")
    expect(conditionText(when('a', 'r', '!contains', 'ok'), 'string')).toBe("steps.a.output.r !contains 'ok'")
    expect(conditionText(when('a', 'n', '==', ' 3 '), 'integer')).toBe('steps.a.output.n == 3')
    expect(conditionText(when('a', 'b', '!=', 'true'), 'boolean')).toBe('steps.a.output.b != true')
    // Whole-number comparisons write a bare number, never quoted.
    expect(conditionText(when('a', 'n', '>', ' 1 '), 'integer')).toBe('steps.a.output.n > 1')
    expect(conditionText(when('a', 'n', '>=', '0'), 'integer')).toBe('steps.a.output.n >= 0')
    expect(conditionText(when('a', 'n', '<', '-3'), 'integer')).toBe('steps.a.output.n < -3')
    expect(conditionText(when('a', 'n', '<=', '5'), 'integer')).toBe('steps.a.output.n <= 5')
    // A name no earlier step returns: written as text, and validateBuilder flags it.
    expect(conditionText(when('a', 'x', '==', '3'), null)).toBe("steps.a.output.x == '3'")
  })
})

describe('reading a stored workflow back', () => {
  it('reads every comparison the server accepts, and nothing else', () => {
    expect(readCondition("steps.check.output.verdict == 'pass'")).toEqual(when('check', 'verdict', '==', 'pass'))
    expect(readCondition('  steps.a-1.output.b_2!="x"  ')).toEqual(when('a-1', 'b_2', '!=', 'x'))
    expect(readCondition("steps.c.output.r contains 'stuck'")).toEqual(when('c', 'r', 'contains', 'stuck'))
    expect(readCondition('steps.c.output.r  !contains  "ok"')).toEqual(when('c', 'r', '!contains', 'ok'))
    expect(readCondition('steps.c.output.n == -3')).toEqual(when('c', 'n', '==', '-3'))
    expect(readCondition('steps.c.output.ok == true')).toEqual(when('c', 'ok', '==', 'true'))
    expect(readCondition('steps.c.output.n > 1')).toEqual(when('c', 'n', '>', '1'))
    expect(readCondition('steps.c.output.n >= 10')).toEqual(when('c', 'n', '>=', '10'))
    expect(readCondition('steps.c.output.n < -3')).toEqual(when('c', 'n', '<', '-3'))
    expect(readCondition('steps.c.output.n <= 0')).toEqual(when('c', 'n', '<=', '0'))
    for (const text of [
      'false',
      '',
      'steps.c.output.r == pass',
      "steps.c.output.r === 'x'",
      'steps.c.output.n == 1.5',
      "steps.c.output.r contains'x'",
      "steps.c.output.r!contains 'x'",
      "steps.c.output.r CONTAINS 'x'",
      "steps.c.output.r == 'a' and steps.c.output.s == 'b'",
      "{{steps.c.output.r}} == 'x'",
    ]) {
      expect(readCondition(text), text).toBeNull()
    }
    expect(readCondition(3)).toBeNull()
  })

  it('reads an output_schema of typed, required fields, with optional allowed values', () => {
    expect(
      readAnswer({
        type: 'object',
        properties: { verdict: { type: 'string', enum: ['pass', 'fail'] }, n: { type: 'integer', enum: [1, 2] }, ok: { type: 'boolean' } },
        required: ['ok', 'verdict', 'n'],
      }),
    ).toEqual([field('verdict', 'string', 'pass, fail'), field('n', 'integer', '1, 2'), field('ok', 'boolean')])
  })

  it.each([
    ['extra schema keys', { type: 'object', properties: { a: { type: 'string' } }, required: ['a'], additionalProperties: false }],
    ['a field that is not required', { type: 'object', properties: { a: { type: 'string' }, b: { type: 'string' } }, required: ['a'] }],
    ['no properties', { type: 'object', properties: {}, required: [] }],
    ['not an object', { type: 'array' }],
    ['an unknown type', { type: 'object', properties: { a: { type: 'number' } }, required: ['a'] }],
    ['two types', { type: 'object', properties: { a: { type: ['string', 'null'] } }, required: ['a'] }],
    ['extra field keys', { type: 'object', properties: { a: { type: 'string', description: 'x' } }, required: ['a'] }],
    ['a value with a comma', { type: 'object', properties: { a: { type: 'string', enum: ['x, y'] } }, required: ['a'] }],
    ['a value with an outer space', { type: 'object', properties: { a: { type: 'string', enum: [' x'] } }, required: ['a'] }],
    ['a repeated value', { type: 'object', properties: { a: { type: 'string', enum: ['x', 'x'] } }, required: ['a'] }],
    ['a true-or-false enum', { type: 'object', properties: { a: { type: 'boolean', enum: [true] } }, required: ['a'] }],
    ['a fraction', { type: 'object', properties: { a: { type: 'integer', enum: [1.5] } }, required: ['a'] }],
    ['a bad name', { type: 'object', properties: { 'a b': { type: 'string' } }, required: ['a b'] }],
  ])('does not read a schema with %s', (_why, schema) => {
    expect(readAnswer(schema)).toBeNull()
  })

  const specStep = (id: string, over: Partial<WorkflowSpecStep> = {}): WorkflowSpecStep => ({
    id, provider: 'claude_code', agent: `${id}-agent`, prompt: `Do ${id}.`, call: null, params: null, retries: null,
    on_failure: null, engine: null, output_schema: null, when: null, next: null, until: null, max_iterations: null,
    on_stall: null, on_no_progress: null, ...over,
  })
  const spec = (steps: WorkflowSpecStep[]): WorkflowSpec => ({ version: 2, name: 'wf', description: '', mode: 'sequential', inputs: {}, steps, path: '/wf/wf.yaml' })

  it('loads a stored answer format and condition into the form, and writes the same file back', () => {
    const loaded = fromSpec(
      spec([
        specStep('check', {
          output_schema: {
            type: 'object',
            properties: { verdict: { type: 'string', enum: ['pass', 'fail'] }, stuck_count: { type: 'integer' }, ok: { type: 'boolean' } },
            required: ['verdict', 'stuck_count', 'ok'],
          },
          next: 'report',
        }),
        specStep('report', { when: "steps.check.output.verdict == 'pass'" }),
      ]),
    )
    expect(loaded.ok).toBe(true)
    if (!loaded.ok) return
    expect(loaded.workflow.steps.map(s => ({ answer: s.answer, condition: s.condition }))).toEqual(
      BRANCH.steps.map(s => ({ answer: s.answer, condition: s.condition })),
    )
    expect(toYaml(loaded.workflow)).toBe(toYaml(BRANCH))
  })

  it('still refuses a schema or a condition it cannot show, naming the step', () => {
    const result = fromSpec(
      spec([
        specStep('check', { output_schema: { type: 'object', properties: { a: { type: 'number' } }, required: ['a'] } }),
        specStep('report', { when: 'steps.check.output.a > 1 and steps.check.output.a < 9' }),
      ]),
    )
    expect(result).toEqual({ ok: false, blocking: ["step 'check': output_schema", "step 'report': when"] })
  })
})

describe('validateBuilder: the answer format and the condition', () => {
  const errorsOf = (steps: BuilderStep[], i: number) => errorsUnder(validateBuilder(workflow(steps)), `steps.${i}`)

  it('passes a branch on an earlier answer', () => {
    expect(validateBuilder(BRANCH)).toEqual({})
  })

  it('checks answer field names: set, valid and unique in the step', () => {
    const errors = errorsOf([step('a', { answer: [field(''), field('bad name'), field('ok'), field('ok')] })], 0)
    expect(errors['answer.0.name']).toBe('Enter a name, or remove this row.')
    expect(errors['answer.1.name']).toBe('Use 1 to 64 letters, digits, "_" or "-".')
    expect(errors['answer.2.name']).toBeUndefined()
    expect(errors['answer.3.name']).toBe('Another field has this name.')
  })

  it('checks allowed values: whole numbers for a whole-number field, and each once', () => {
    const errors = errorsOf(
      [step('a', { answer: [field('n', 'integer', '1, two'), field('s', 'string', 'x, y, x'), field('m', 'integer', '1, 01')] })],
      0,
    )
    expect(errors['answer.0.allowed']).toBe('Use whole numbers, separated by commas.')
    expect(errors['answer.1.allowed']).toBe('List each value once.')
    expect(errors['answer.2.allowed']).toBe('List each value once.')
  })

  it('needs a name an earlier step returns', () => {
    const answer = [field('verdict', 'string', 'pass, fail')]
    expect(errorsOf([step('a', { answer }), step('b', { condition: when('', '') })], 1)['condition.field']).toBe(
      'Pick a name an earlier step returns.',
    )
    expect(errorsOf([step('a', { answer }), step('b', { condition: when('a', 'nope', '==', 'x') })], 1)['condition.field']).toBe(
      'No earlier step returns this name. Pick another.',
    )
    // A step cannot read a step that runs after it.
    expect(errorsOf([step('b', { condition: when('a', 'verdict', '==', 'pass') }), step('a', { answer })], 0)['condition.field']).toBe(
      'No earlier step returns this name. Pick another.',
    )
  })

  it('checks the value against the field it compares', () => {
    const answer = [field('verdict', 'string', 'pass, fail'), field('note', 'string'), field('n', 'integer', '1, 2'), field('ok', 'boolean')]
    const value = (c: BuilderCondition) => errorsOf([step('a', { answer }), step('b', { condition: c })], 1)
    expect(value(when('a', 'verdict', '==', 'maybe'))['condition.value']).toBe('Use one of: pass, fail.')
    expect(value(when('a', 'note', '==', ''))['condition.value']).toBe('Enter a value.')
    expect(value(when('a', 'note', '==', `it's "x"`))['condition.value']).toBe('The value cannot hold both \' and ".')
    expect(value(when('a', 'n', '==', 'three'))['condition.value']).toBe('Use a whole number, up to 18 digits.')
    expect(value(when('a', 'n', '==', '3'))['condition.value']).toBe('Use one of: 1, 2.')
    expect(value(when('a', 'n', '==', '+2'))['condition.value']).toBe('Use a whole number, up to 18 digits.')
    expect(value(when('a', 'n', '!=', '2'))).toEqual({})
    expect(value(when('a', 'ok', '==', 'yes'))['condition.value']).toBe('Pick true or false.')
    expect(value(when('a', 'note', 'contains', ''))['condition.value']).toBe('Enter the text to look for.')
    expect(value(when('a', 'verdict', 'contains', 'xyz'))['condition.value']).toBe('None of the allowed values holds this text.')
    expect(value(when('a', 'verdict', 'contains', 'PA'))).toEqual({})
    // The match ignores case as the server's casefold does, so "ß" matches "SS".
    const street = [step('a', { answer: [field('street', 'string', 'Straße, Weg')] })]
    expect(errorsOf([...street, step('b', { condition: when('a', 'street', 'contains', 'STRASSE') })], 1)).toEqual({})
    expect(value(when('a', 'n', 'contains', '1'))['condition.op']).toBe('contains works on text only.')
  })
})

describe('followRenames, namesBefore and exampleAnswer', () => {
  it('keeps a condition on the same field when the step or the field is renamed', () => {
    const before = BRANCH.steps[0]
    const renamedStep = { ...before, id: 'dlq-check' }
    const steps = followRenames([renamedStep, BRANCH.steps[1]], before, renamedStep)
    expect(steps[1].condition).toEqual(when('dlq-check', 'verdict', '==', 'pass'))
    expect(steps[0]).toBe(renamedStep)

    const renamedField = { ...before, answer: [field('result', 'string', 'pass, fail'), ...before.answer.slice(1)] }
    expect(followRenames([renamedField, BRANCH.steps[1]], before, renamedField)[1].condition).toEqual(
      when('check', 'result', '==', 'pass'),
    )
  })

  it('leaves alone a condition with no name picked, and maps no field when fields are added or removed', () => {
    const before = BRANCH.steps[0]
    const unpicked = step('x', { condition: when('', '') })
    const renamed = { ...before, id: '' }
    expect(followRenames([renamed, unpicked], before, renamed)[1]).toBe(unpicked)
    const fewer = { ...before, answer: before.answer.slice(1) }
    expect(followRenames([fewer, BRANCH.steps[1]], before, fewer)[1]).toBe(BRANCH.steps[1])
  })

  it('lists only the names earlier steps return, and leaves out a bad or repeated name', () => {
    const steps = [
      step('a', { answer: [field('x'), field('bad name'), field('x')] }),
      step('b', { answer: [field('y', 'boolean')] }),
      step('c', { answer: [field('z')] }),
    ]
    const names = (i: number) => namesBefore(steps, i).map((n: ReturnedName) => `${n.stepId}.${n.field.name}`)
    expect(names(0)).toEqual([])
    expect(names(2)).toEqual(['a.x', 'b.y'])
  })

  it('shows an example answer with the first allowed value, or a sample of each type', () => {
    expect(exampleAnswer([field('verdict', 'string', 'pass, fail'), field('n', 'integer'), field('ok', 'boolean'), field('note'), field('')])).toBe(
      '{"verdict": "pass", "n": 3, "ok": true, "note": "some text"}',
    )
  })
})

// A host for StepEditor with the names earlier steps return.
function Harness({ initial, earlier }: { initial: BuilderStep; earlier: ReturnedName[] }) {
  const [current, setCurrent] = useState<BuilderStep>(initial)
  return (
    <>
      <StepEditor step={current} index={1} providers={PROVIDERS} earlier={earlier} onChange={patch => setCurrent(s => applyStepPatch(s, patch))} />
      <pre data-testid="state">{JSON.stringify(current)}</pre>
    </>
  )
}
const state = (): BuilderStep => JSON.parse(screen.getByTestId('state').textContent as string)

describe('Run this step', () => {
  const EARLIER: ReturnedName[] = [
    { stepId: 'collect', field: field('response') },
    { stepId: 'check', field: field('verdict', 'string', 'pass, fail') },
    { stepId: 'check', field: field('stuck_count', 'integer') },
    { stepId: 'check', field: field('ok', 'boolean') },
  ]

  it('runs every time until Only if is picked, then reads the nearest step first, grouped by step', () => {
    render(<Harness initial={step('report')} earlier={EARLIER} />)
    expect(screen.getByLabelText('When step 2 runs')).toHaveValue('always')
    expect(screen.getByTestId('step-2-run-hint')).toHaveTextContent('Runs every time.')
    fireEvent.change(screen.getByLabelText('When step 2 runs'), { target: { value: 'if' } })
    expect(state().condition).toEqual(when('check', 'verdict', '==', 'pass'))
    const names = screen.getByLabelText('What step 2 checks')
    expect(within(names).getAllByRole('group').map(g => g.getAttribute('label'))).toEqual(['collect returns', 'check returns'])
    expect(within(names).getAllByRole('option').map(o => o.textContent)).toEqual([
      'collect › response',
      'check › verdict',
      'check › stuck_count',
      'check › ok',
    ])
    // Allowed values come as a list.
    expect(screen.getByLabelText('Value step 2 compares with').tagName).toBe('SELECT')
    fireEvent.change(screen.getByLabelText('Value step 2 compares with'), { target: { value: 'fail' } })
    expect(state().condition?.value).toBe('fail')
    fireEvent.change(screen.getByLabelText('When step 2 runs'), { target: { value: 'always' } })
    expect(state().condition).toBeNull()
  })

  it('offers contains for text only, and fits the value to the picked name', () => {
    render(<Harness initial={step('report', { condition: when('check', 'verdict', '==', 'pass') })} earlier={EARLIER} />)
    const ops = () => within(screen.getByLabelText('How step 2 compares')).getAllByRole('option').map(o => o.textContent)
    expect(ops()).toEqual(['is', 'is not', 'contains', 'does not contain'])

    fireEvent.change(screen.getByLabelText('What step 2 checks'), { target: { value: 'check.ok' } })
    expect(state().condition).toEqual(when('check', 'ok', '==', 'true'))
    expect(ops()).toEqual(['is', 'is not'])
    expect(within(screen.getByLabelText('Value step 2 compares with')).getAllByRole('option').map(o => o.textContent)).toEqual(['true', 'false'])

    fireEvent.change(screen.getByLabelText('What step 2 checks'), { target: { value: 'check.stuck_count' } })
    expect(screen.getByLabelText('Value step 2 compares with').tagName).toBe('INPUT')

    fireEvent.change(screen.getByLabelText('What step 2 checks'), { target: { value: 'collect.response' } })
    expect(screen.getByTestId('step-2-run-hint')).toHaveTextContent('Use contains, or give the field allowed values.')
    fireEvent.change(screen.getByLabelText('How step 2 compares'), { target: { value: 'contains' } })
    fireEvent.change(screen.getByLabelText('Value step 2 compares with'), { target: { value: 'stuck' } })
    expect(state().condition).toEqual(when('collect', 'response', 'contains', 'stuck'))
    expect(screen.getByTestId('step-2-run-hint')).toHaveTextContent('The match ignores case.')
  })

  it('keeps a name no earlier step returns, so it can be seen and replaced', () => {
    render(<Harness initial={step('report', { condition: when('gone', 'verdict', '==', 'pass') })} earlier={EARLIER} />)
    expect(screen.getByLabelText('What step 2 checks')).toHaveValue('gone.verdict')
    expect(screen.getByRole('option', { name: 'gone › verdict' })).toBeInTheDocument()
  })

  it('cannot turn on Only if before an earlier step has an answer format', () => {
    render(<Harness initial={step('report')} earlier={[]} />)
    expect(screen.getByRole('option', { name: 'Only if' })).toBeDisabled()
    expect(screen.getByTestId('step-2-run-hint')).toHaveTextContent('Only if needs an earlier step with an answer format.')
  })
})

describe('Answer format', () => {
  it('adds a field, sets its type and allowed values, and shows an example answer', () => {
    render(<Harness initial={step('check')} earlier={[]} />)
    fireEvent.click(screen.getByRole('button', { name: /Add field/ }))
    fireEvent.change(screen.getByLabelText('Step 2 answer field 1 name'), { target: { value: 'verdict' } })
    fireEvent.change(screen.getByLabelText('Step 2 answer field 1 allowed values'), { target: { value: 'pass, fail' } })
    expect(state().answer).toEqual([field('verdict', 'string', 'pass, fail')])
    expect(screen.getByTestId('step-2-answer-example')).toHaveTextContent('{"verdict": "pass"}')

    fireEvent.change(screen.getByLabelText('Step 2 answer field 1 type'), { target: { value: 'boolean' } })
    expect(state().answer).toEqual([field('verdict', 'boolean')])
    expect(screen.getByLabelText('Step 2 answer field 1 allowed values')).toBeDisabled()

    fireEvent.click(screen.getByRole('button', { name: 'Remove step 2 answer field 1' }))
    expect(state().answer).toEqual([])
    expect(screen.queryByTestId('step-2-answer-example')).toBeNull()
  })
})

describe('WorkflowBuilder: a branch on an earlier answer', () => {
  beforeEach(() => {
    vi.spyOn(api, 'listProviders').mockResolvedValue(PROVIDERS)
    vi.spyOn(api, 'searchProfiles').mockImplementation(async q => [result(q)])
    vi.spyOn(api, 'getProfile').mockImplementation(async name => ({ name, description: '', provider: 'claude_code' }))
    vi.spyOn(api, 'validateWorkflowSource').mockResolvedValue({ status: 'pass', errors: [] })
  })

  async function fillStep(n: number, agent: string) {
    fireEvent.change(screen.getByLabelText(`Search profiles for step ${n}`), { target: { value: agent } })
    const pick = await screen.findByRole('button', { name: `Use profile ${agent}` })
    await act(async () => { fireEvent.click(pick) })
    await waitFor(() => expect(screen.getByLabelText(`Provider for step ${n}`)).toHaveValue('claude_code'))
    fireEvent.change(screen.getByLabelText(`Prompt for step ${n}`), { target: { value: `Do step ${n}.` } })
  }
  const yaml = () => (screen.getByLabelText('Workflow YAML') as HTMLTextAreaElement).value

  it('writes the answer format and the condition, follows a renamed step, and saves them', async () => {
    const create = vi.spyOn(api, 'createWorkflow').mockResolvedValue({
      name: 'nightly-check', path: '/wf/nightly-check.yaml', content_hash: 'h1', findings: [], status: 'pass', reserved_notes: [],
    })
    const onSaved = vi.fn()
    render(<WorkflowBuilder mode="create" onClose={() => {}} onSaved={onSaved} />)
    fireEvent.change(screen.getByLabelText('Workflow name'), { target: { value: 'nightly-check' } })
    await fillStep(1, 'dlq-checker')
    // The first step has nothing earlier to read.
    expect(screen.queryByTestId('step-1-run')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: /Add field/ }))
    fireEvent.change(screen.getByLabelText('Step 1 answer field 1 name'), { target: { value: 'verdict' } })
    fireEvent.change(screen.getByLabelText('Step 1 answer field 1 allowed values'), { target: { value: 'pass, fail' } })

    fireEvent.click(screen.getByRole('button', { name: /Add step/ }))
    await fillStep(2, 'report-writer')
    fireEvent.change(screen.getByLabelText('When step 2 runs'), { target: { value: 'if' } })
    expect(yaml()).toContain(`"when": "steps.step-1.output.verdict == 'pass'"`)
    expect(yaml()).toContain('"enum": ["pass", "fail"]')
    expect(screen.getByTestId('flow-condition-2')).toHaveTextContent('if step-1.verdict is pass')

    // Renaming step 1 carries the condition along.
    fireEvent.change(screen.getByLabelText('Step 1 id'), { target: { value: 'check' } })
    expect(yaml()).toContain(`"when": "steps.check.output.verdict == 'pass'"`)
    expect(screen.getByLabelText('What step 2 checks')).toHaveValue('check.verdict')

    fireEvent.click(screen.getByRole('button', { name: 'Create workflow' }))
    await waitFor(() => expect(onSaved).toHaveBeenCalled())
    const [, source] = create.mock.calls[0]
    expect(source).toContain('"output_schema":')
    expect(source).toContain('"required": ["verdict"]')
    expect(source).toContain(`"when": "steps.check.output.verdict == 'pass'"`)
  })

  it('shows a condition that no longer has its name, and blocks Save until it is fixed', async () => {
    const create = vi.spyOn(api, 'createWorkflow')
    render(<WorkflowBuilder mode="create" onClose={() => {}} onSaved={() => {}} />)
    fireEvent.change(screen.getByLabelText('Workflow name'), { target: { value: 'nightly-check' } })
    await fillStep(1, 'dlq-checker')
    fireEvent.click(screen.getByRole('button', { name: /Add field/ }))
    fireEvent.change(screen.getByLabelText('Step 1 answer field 1 name'), { target: { value: 'verdict' } })
    fireEvent.click(screen.getByRole('button', { name: /Add step/ }))
    await fillStep(2, 'report-writer')
    fireEvent.change(screen.getByLabelText('When step 2 runs'), { target: { value: 'if' } })
    fireEvent.change(screen.getByLabelText('Value step 2 compares with'), { target: { value: 'pass' } })
    fireEvent.click(screen.getByRole('button', { name: 'Remove step 1 answer field 1' }))
    fireEvent.click(screen.getByRole('button', { name: 'Create workflow' }))
    expect(await screen.findByText('No earlier step returns this name. Pick another.')).toBeInTheDocument()
    expect(create).not.toHaveBeenCalled()
  })
})
