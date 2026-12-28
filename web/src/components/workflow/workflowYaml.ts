// workflowYaml: the workflow builder's data model, the YAML it writes, and its
// client-side checks.
//
// The browser never parses YAML. Edit loads `GET /workflows/{name}`, which is
// the spec as the server parsed it (JSON), and `fromSpec` maps that into
// builder state. Save regenerates the whole file with `toYaml`, so comments in
// the file are not kept.
//
// `toYaml` writes every key and every string as a JSON string literal. JSON
// strings are valid YAML double-quoted scalars, so no YAML library is needed
// and no value can be read back as a number, a bool, a null or a structure.
// Ints and bools are written bare.
//
// A step's params come in two parts. The params its agent profile declares
// (`GET /agents/profiles/{name}`) get one typed row each, and free-form rows
// hold every other name. Every param value is fixed here and saved in the
// file. Nothing about a param is asked at run time.

import type { ProfileParamDecl, WorkflowInputDecl, WorkflowSpec, WorkflowSpecStep, WorkflowStepCall } from '../../api'

export type StepCall = WorkflowStepCall

/** Call types in the order the builder offers them. */
export const STEP_CALLS: readonly StepCall[] = ['handoff', 'assign', 'send_message']

/** Call types that validate and save but are refused at run time (not built yet). */
export const RESERVED_CALLS: ReadonlySet<StepCall> = new Set<StepCall>(['assign', 'send_message'])

export function isReservedCall(call: StepCall | null | undefined): boolean {
  return !!call && RESERVED_CALLS.has(call)
}

export type InputType = WorkflowInputDecl['type']

export const INPUT_TYPES: readonly InputType[] = ['string', 'int', 'bool', 'path']

export type OnFailure = '' | 'halt' | 'continue'

export interface BuilderParam {
  key: string
  value: string
}

/** The kinds of value a profile param takes. */
export type ProfileParamType = 'string' | 'int' | 'bool'

/** A param the step's profile declares, as the builder uses it. */
export interface DeclaredParam {
  name: string
  type: ProfileParamType
  required: boolean
  /** The declared default as text (1 is "1", false is "false"), or null. */
  default: string | null
  /** Empty when the profile gives none. */
  description: string
  /** The allowed values as text, or null when the param has no enum. */
  enum: string[] | null
}

/**
 * What the builder knows about the params the step's profile declares.
 *
 * - `unknown`: no profile, or it has not been read.
 * - `loading`: the edit load is reading it.
 * - `error`: the read failed, so every param is a free-form row.
 * - `ready`: the declaration, which can be empty, with one value per declared
 *   param, in declaration order. An empty value means not set.
 */
export type DeclaredParams =
  | { status: 'unknown' }
  | { status: 'loading' }
  | { status: 'error' }
  | { status: 'ready'; params: DeclaredParam[]; values: string[] }

export interface BuilderInput {
  name: string
  type: InputType
  required: boolean
  /** The default as typed. null means no default. */
  default: string | null
}

/** The type of one field a step returns, as its output_schema declares it. */
export type AnswerType = 'string' | 'integer' | 'boolean'

/** Answer types in the order the builder offers them. */
export const ANSWER_TYPES: readonly AnswerType[] = ['string', 'integer', 'boolean']

/** How the builder names each answer type. */
export const ANSWER_TYPE_LABELS: Record<AnswerType, string> = {
  string: 'text',
  integer: 'whole number',
  boolean: 'true or false',
}

/** One field of a step's answer format. Every field is required, so a later step can always read it. */
export interface AnswerField {
  name: string
  type: AnswerType
  /** The allowed values as typed, separated by commas. Empty means any value. A true-or-false field has none. */
  allowed: string
}

/** The comparisons `when` supports. */
export type ConditionOp = '==' | '!=' | '>' | '>=' | '<' | '<=' | 'contains' | '!contains'

/** How the builder names each comparison. */
export const CONDITION_OP_LABELS: Record<ConditionOp, string> = {
  '==': 'is',
  '!=': 'is not',
  '>': 'is more than',
  '>=': 'is at least',
  '<': 'is less than',
  '<=': 'is at most',
  contains: 'contains',
  '!contains': 'does not contain',
}

/**
 * The comparisons a field of `type` offers. A whole-number field also offers the four
 * numeric comparisons; text offers contains and !contains; true-or-false offers only is
 * and is not.
 */
export function conditionOps(type: AnswerType): ConditionOp[] {
  if (type === 'integer') return ['==', '!=', '>', '>=', '<', '<=']
  if (type === 'string') return ['==', '!=', 'contains', '!contains']
  return ['==', '!=']
}

const TEXT_OPS: ReadonlySet<ConditionOp> = new Set<ConditionOp>(['contains', '!contains'])

/** True for contains and !contains, which look for text inside a text answer. */
export function isTextOp(op: ConditionOp): boolean {
  return TEXT_OPS.has(op)
}

const NUMERIC_OPS: ReadonlySet<ConditionOp> = new Set<ConditionOp>(['>', '>=', '<', '<='])

/** True for the four whole-number comparisons, which take a bare number, not a quoted value. */
export function isNumericOp(op: ConditionOp): boolean {
  return NUMERIC_OPS.has(op)
}

/** When a step runs: only if one field of an earlier step's answer matches a value. */
export interface BuilderCondition {
  /** The earlier step whose answer it reads, by id. Empty until picked. */
  stepId: string
  /** The field of that answer. Empty until picked. */
  field: string
  op: ConditionOp
  /** The value as typed: text without quotes, a whole number, or true or false. */
  value: string
}

/**
 * One case of a step's "Then ... Decide": a comparison and where the run goes
 * when it holds. `condition` null is the "Otherwise" case, which always holds and
 * must be last. An empty `to` ends the run.
 */
export interface BuilderNextCase {
  condition: BuilderCondition | null
  to: string
}

/**
 * Where the run goes after a step, written as its `next`. A step id, the end of
 * the run, or a decision: the first case whose comparison holds wins.
 */
export type BuilderNext =
  | { kind: 'step'; to: string }
  | { kind: 'end' }
  | { kind: 'decide'; cases: BuilderNextCase[] }

/** The step a `next` sends the run to without deciding, or '' when it ends the run or decides. */
export function plainTarget(next: BuilderNext): string {
  return next.kind === 'step' ? next.to : ''
}

export interface BuilderStep {
  id: string
  provider: string
  agent: string
  call: StepCall
  /**
   * Free-form params: names the profile does not declare, in the order they
   * were added. While the declaration is not known, every param is here.
   */
  params: BuilderParam[]
  /** The params the profile declares, and their values. */
  declared: DeclaredParams
  prompt: string
  /** As typed. Empty means not set, so the engine default applies. */
  retries: string
  /** Empty means not set. */
  onFailure: OnFailure
  /** The fields this step returns, written as its output_schema. Empty writes none. */
  answer: AnswerField[]
  /** When the step runs, written as its `when`. null means every time. */
  condition: BuilderCondition | null
  /**
   * Where the run goes after this step, written as its `next`. Every step has
   * one: the builder writes an explicit `next` on every step, and a new step
   * ends the run until it is pointed somewhere.
   */
  next: BuilderNext
}

/** A change to one step: the new field values, or a function of the newest step that returns them. */
export type StepPatch = Partial<BuilderStep> | ((step: BuilderStep) => Partial<BuilderStep>)

export function applyStepPatch(step: BuilderStep, patch: StepPatch): BuilderStep {
  return { ...step, ...(typeof patch === 'function' ? patch(step) : patch) }
}

/** A builder workflow. `mode` is not stored: the builder only writes sequential workflows. */
export interface BuilderWorkflow {
  name: string
  description: string
  inputs: BuilderInput[]
  steps: BuilderStep[]
}

/**
 * The YAML format the builder writes, the server's WORKFLOW_FORMAT_VERSION. A
 * stored file in an older format is upgraded before the builder opens it.
 */
export const FORMAT_VERSION = 2

// The server's rules (constants.WORKFLOW_NAME_RE and the params rules in the
// builder contract). The server checks them again on every write.
export const NAME_RE = /^[A-Za-z0-9_-]{1,64}$/
export const PARAM_KEY_RE = /^[A-Za-z][A-Za-z0-9_.-]{0,63}$/
export const MAX_PARAMS = 32
export const MAX_PARAM_VALUE_CHARS = 512
/**
 * A line break of any kind: the characters Python's str.splitlines() splits on, as
 * constants.WORKFLOW_STEP_PARAM_LINE_BREAK_RE lists them. A param value is one line.
 */
export const LINE_BREAK_RE = /[\n\r\v\f\u001c-\u001e\u0085\u2028\u2029]/
/** The engine's placeholder pattern. Param values are fixed, so none may hold one. */
export const PLACEHOLDER_RE = /\{\{\s*([^{}]+?)\s*\}\}/
const PROMPT_PLACEHOLDER_RE = /\{\{\s*([^{}]+?)\s*\}\}/g
const PROMPT_STEP_REF_RE = /^steps\.([A-Za-z0-9_-]+)\.output\.([A-Za-z0-9_-]+)$/

/**
 * The step ids whose answer a prompt reads through `{{steps.<id>.output.<field>}}`,
 * in order, without repeats. Parsed as the engine's `_reads_skipped_answer`
 * parses them.
 */
export function promptStepRefs(prompt: string | null | undefined): string[] {
  const out: string[] = []
  if (typeof prompt !== 'string') return out
  for (const match of prompt.matchAll(PROMPT_PLACEHOLDER_RE)) {
    const ref = PROMPT_STEP_REF_RE.exec(match[1].trim())
    if (ref && !out.includes(ref[1])) out.push(ref[1])
  }
  return out
}

/** A declared int param, as the server checks it. */
const PARAM_INT_RE = /^-?[0-9]{1,18}$/
const MAX_ENUM_VALUES = 32
const MAX_DESCRIPTION_CHARS = 200
/** An enum error names at most this many values. */
const MAX_LISTED_VALUES = 10
/** The most fields a step's answer format can have. */
export const MAX_ANSWER_FIELDS = 32

export function newStep(id: string): BuilderStep {
  return {
    id,
    provider: '',
    agent: '',
    call: 'handoff',
    params: [],
    declared: { status: 'unknown' },
    prompt: '',
    retries: '',
    onFailure: '',
    answer: [],
    condition: null,
    next: { kind: 'end' },
  }
}

export function newInput(): BuilderInput {
  return { name: '', type: 'string', required: false, default: null }
}

export function emptyWorkflow(): BuilderWorkflow {
  return { name: '', description: '', inputs: [], steps: [newStep('step-1')] }
}

/** The first `step-N` id that no step uses yet. */
export function nextStepId(steps: BuilderStep[]): string {
  const used = new Set(steps.map(s => s.id))
  let n = steps.length + 1
  while (used.has(`step-${n}`)) n++
  return `step-${n}`
}

/**
 * `steps` with a new last step, which the step above it now goes to. The new
 * step ends the run, so the list reads as one path until it is pointed
 * elsewhere. A previous last step that decides is left as it is: its cases
 * already say where the run goes.
 */
export function appendStep(steps: BuilderStep[]): BuilderStep[] {
  const added = newStep(nextStepId(steps))
  const last = steps[steps.length - 1]
  if (!last || last.next.kind === 'decide') return [...steps, added]
  return [...steps.slice(0, -1), { ...last, next: { kind: 'step', to: added.id } }, added]
}

/** A `next` with every target that named `from` pointing at `to` instead ('' ends the run). */
function retarget(next: BuilderNext, from: string, to: string): BuilderNext {
  if (next.kind === 'step') return next.to === from ? (to === '' ? { kind: 'end' } : { kind: 'step', to }) : next
  if (next.kind === 'decide') {
    return { kind: 'decide', cases: next.cases.map(c => (c.to === from ? { ...c, to } : c)) }
  }
  return next
}

/**
 * `steps` without the step at `index`, with every `next` that pointed at it
 * bridged to where that step itself went. A step the builder removes should not
 * leave a dangling target behind, and bridging keeps the rest of the path
 * joined up. A removed step that decides cannot be bridged, so the form asks
 * for a new target instead of quietly ending the run: a plain `next` that
 * named it is left with no step picked ("Pick a step, or end the run."), and a
 * case that named it keeps the old id ("No step has this id. Pick another."),
 * because an empty case target already means "end the run".
 */
export function dropStep(steps: BuilderStep[], index: number): BuilderStep[] {
  const gone = steps[index]
  if (!gone) return steps
  const rest = steps.filter((_, i) => i !== index)
  if (gone.next.kind === 'decide') {
    return rest.map(step =>
      step.next.kind === 'step' && step.next.to === gone.id ? { ...step, next: { kind: 'step', to: '' } } : step,
    )
  }
  const bridge = gone.next.kind === 'step' ? gone.next.to : ''
  return rest.map(step => {
    const next = retarget(step.next, gone.id, bridge)
    return next === step.next ? step : { ...step, next }
  })
}

// The params a profile declares.

const isScalar = (value: unknown): value is string | number | boolean =>
  typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean'

/**
 * The params a profile declares, from the `params` of
 * `GET /agents/profiles/{name}`, in declaration order.
 *
 * Profile content is untrusted, so this reads it defensively and keeps every
 * size bounded: at most MAX_PARAMS entries, only names that pass PARAM_KEY_RE,
 * and at most MAX_ENUM_VALUES enum values. A missing or unknown type reads as
 * string, a missing required as false. Defaults and enum values become text.
 * A required param keeps no default, and a bool keeps no enum.
 */
export function readDeclaredParams(raw: unknown): DeclaredParam[] {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return []
  const out: DeclaredParam[] = []
  for (const [name, entry] of Object.entries(raw as Record<string, unknown>)) {
    if (out.length >= MAX_PARAMS) break
    if (!PARAM_KEY_RE.test(name) || !entry || typeof entry !== 'object' || Array.isArray(entry)) continue
    const decl = entry as ProfileParamDecl
    const type: ProfileParamType = decl.type === 'int' || decl.type === 'bool' ? decl.type : 'string'
    const required = decl.required === true
    const listed = type !== 'bool' && Array.isArray(decl.enum) ? decl.enum : []
    const choices = [...new Set(listed.filter(isScalar).map(String))].filter(v => v !== '').slice(0, MAX_ENUM_VALUES)
    const fallback = !required && isScalar(decl.default) ? String(decl.default) : ''
    const description = typeof decl.description === 'string' ? decl.description.slice(0, MAX_DESCRIPTION_CHARS * 2) : ''
    out.push({
      name,
      type,
      required,
      default: fallback === '' ? null : fallback,
      // Counted in code points, so a cut never splits a character.
      description: [...description].slice(0, MAX_DESCRIPTION_CHARS).join(''),
      enum: choices.length > 0 ? choices : null,
    })
  }
  return out
}

/**
 * The params a step writes: the declared ones that have a value, in
 * declaration order, then the free-form rows in their order.
 */
export function writtenParams(step: BuilderStep): BuilderParam[] {
  const declared = step.declared.status === 'ready' ? step.declared : null
  const fromProfile = declared
    ? declared.params.flatMap((p, k) => (declared.values[k] ? [{ key: p.name, value: declared.values[k] }] : []))
    : []
  return [...fromProfile, ...step.params]
}

/**
 * The patch for a step whose profile declaration has arrived.
 *
 * Each declared name keeps the value it already has. Without one, it takes the
 * value of a free-form row with the same name, and that row leaves the
 * free-form rows. Still without one, it takes the declared default when
 * `prefill` is set. Values for names the profile does not declare are dropped.
 * The other free-form rows stay as they are.
 */
export function applyDeclaredParams(step: BuilderStep, params: DeclaredParam[], prefill: boolean): Partial<BuilderStep> {
  const before = step.declared.status === 'ready' ? step.declared : null
  const free = [...step.params]
  const values = params.map(param => {
    const k = before ? before.params.findIndex(p => p.name === param.name) : -1
    let value = before && k >= 0 ? (before.values[k] ?? '') : ''
    if (value === '') {
      const j = free.findIndex(p => p.key === param.name)
      if (j >= 0) value = free.splice(j, 1)[0].value
    }
    if (value === '' && prefill && param.default !== null) value = param.default
    return value
  })
  return { params: free, declared: { status: 'ready', params, values } }
}

/**
 * The patch for a step whose profile could not be read. Its params cannot be
 * checked, so every param becomes a free-form row, in the order the step
 * writes them.
 */
export function dropDeclaredParams(step: BuilderStep): Partial<BuilderStep> {
  return { params: writtenParams(step), declared: { status: 'error' } }
}

// The answer format and `when`.

/** A field's allowed values, from the comma-separated text: trimmed, with empty ones dropped. */
export function allowedValues(field: AnswerField): string[] {
  if (field.type === 'boolean') return []
  return field.allowed.split(',').map(v => v.trim()).filter(v => v !== '')
}

/** One name an earlier step returns, as "Run this step" offers it. */
export interface ReturnedName {
  stepId: string
  field: AnswerField
}

/**
 * The names the steps before `index` return, in step order, then field order: the
 * choices for "Run this step". A name that is not valid, or that repeats in its step,
 * is left out until it is fixed.
 */
export function namesBefore(steps: BuilderStep[], index: number): ReturnedName[] {
  const out: ReturnedName[] = []
  for (const step of steps.slice(0, Math.max(0, index))) {
    const seen = new Set<string>()
    for (const field of step.answer) {
      if (!NAME_RE.test(field.name) || seen.has(field.name)) continue
      seen.add(field.name)
      out.push({ stepId: step.id, field })
    }
  }
  return out
}

/**
 * The names a `next` case of the step at `index` may read: the names earlier
 * steps return, then the step's own, which a decision most often reads. `when`
 * reads only earlier steps (namesBefore); a decision runs after its own step,
 * so its own answer has arrived.
 */
export function namesAt(steps: BuilderStep[], index: number): ReturnedName[] {
  const own = steps[index]
  if (!own) return namesBefore(steps, index)
  return [...namesBefore(steps, index), ...namesBefore([own], 1)]
}

const matchIn = (names: ReturnedName[], condition: BuilderCondition): AnswerField | null => {
  const match = names.find(n => n.stepId === condition.stepId && n.field.name === condition.field)
  return match ? match.field : null
}

/** The answer field a condition of the step at `index` reads, or null when no earlier step returns it. */
export function findAnswerField(steps: BuilderStep[], index: number, condition: BuilderCondition): AnswerField | null {
  return matchIn(namesBefore(steps, index), condition)
}

/** The answer field a `next` case of the step at `index` reads, or null when nothing it may read returns it. */
export function findCaseField(steps: BuilderStep[], index: number, condition: BuilderCondition): AnswerField | null {
  return matchIn(namesAt(steps, index), condition)
}

/** A text value as the condition grammar writes it, or null when it holds both kinds of quote. */
function conditionString(value: string): string | null {
  if (!value.includes("'")) return `'${value}'`
  if (!value.includes('"')) return `"${value}"`
  return null
}

/**
 * The `when` text for a condition. `type` is the type of the field it reads, or null
 * when that field is not known: the value is then written as text. A value that fails
 * `validateBuilder` is still written, so the preview always shows something.
 */
export function conditionText(condition: BuilderCondition, type: AnswerType | null): string {
  const ref = `steps.${condition.stepId}.output.${condition.field}`
  const asText = !isNumericOp(condition.op) && (isTextOp(condition.op) || type === 'string' || type === null)
  const literal = asText ? (conditionString(condition.value) ?? `'${condition.value}'`) : condition.value.trim()
  return `${ref} ${condition.op} ${literal}`
}

/** A condition in plain words, for the flow preview: "if check.verdict is pass". Null until a name is picked. */
export function conditionLabel(condition: BuilderCondition | null): string | null {
  if (!condition || condition.stepId === '' || condition.field === '') return null
  return `if ${condition.stepId}.${condition.field} ${CONDITION_OP_LABELS[condition.op]} ${condition.value}`
}

/**
 * Where a step sends the run, in plain words for the flow preview: "then
 * check-dlq", "then the run ends", or "decides between 2 paths".
 */
export function nextLabel(next: BuilderNext): string {
  if (next.kind === 'end') return 'then the run ends'
  if (next.kind === 'step') return next.to === '' ? 'then nowhere yet' : `then ${next.to}`
  const n = next.cases.length
  return `decides between ${n} path${n === 1 ? '' : 's'}`
}

/**
 * An example of the answer an answer format asks for, as one line of JSON, such as
 * `{"verdict": "pass", "stuck_count": 3}`. Each field shows its first allowed value,
 * or a sample of its type. A field with no name yet is left out.
 */
export function exampleAnswer(fields: AnswerField[]): string {
  const parts = fields
    .filter(f => f.name !== '')
    .map(f => {
      const first = allowedValues(f)[0]
      const sample =
        f.type === 'boolean' ? true : f.type === 'integer' ? Number(intText(first ?? '') ?? 3) : (first ?? 'some text')
      return `${JSON.stringify(f.name)}: ${JSON.stringify(sample)}`
    })
  return `{${parts.join(', ')}}`
}

/** The first value a condition on `field` offers: true for a true-or-false field, else its first allowed value. */
export function firstConditionValue(field: AnswerField): string {
  if (field.type === 'boolean') return 'true'
  return allowedValues(field)[0] ?? ''
}

/**
 * Keep every condition on the same answer field when a step's id or one of its
 * field names changes. `before` and `after` are that step before and after the
 * change. A condition that reads `before.id` follows the new id, and, when a field
 * was renamed in place, the new field name. A condition no name is picked for yet
 * is left alone. Steps that do not change come back as the same objects.
 */
export function followRenames(
  steps: BuilderStep[],
  before: BuilderStep,
  after: BuilderStep,
  /**
   * The id the step had before it was cleared, when `before.id` is empty. An id
   * cleared to empty leaves the targets on the old id, so the first keystroke
   * after that moves them from this id, as conditions move from the empty one.
   */
  formerId?: string,
): BuilderStep[] {
  const renamed = new Map<string, string>()
  if (before.answer.length === after.answer.length) {
    before.answer.forEach((field, j) => {
      if (field.name !== after.answer[j].name) renamed.set(field.name, after.answer[j].name)
    })
  }
  if (before.id === after.id && renamed.size === 0) return steps
  // A condition that reads the renamed step, by `when` or by a `next` case.
  const follow = (c: BuilderCondition | null): BuilderCondition | null => {
    if (!c || c.field === '' || c.stepId !== before.id) return c
    const field = renamed.get(c.field) ?? c.field
    if (c.stepId === after.id && field === c.field) return c
    return { ...c, stepId: after.id, field }
  }
  // A target follows the new id only when there is one: an id cleared to empty
  // leaves the target as it was, so the form asks for it instead of quietly
  // ending the run there. Typing an id again moves the targets from `formerId`.
  // An empty target is never moved: it is a case that ends the run, or a target
  // not picked yet.
  const from = before.id === '' ? formerId ?? '' : before.id
  const moveTargets = (next: BuilderNext): BuilderNext =>
    from === '' || from === after.id || after.id === '' ? next : retarget(next, from, after.id)
  const followNext = (next: BuilderNext): BuilderNext => {
    const moved = moveTargets(next)
    if (moved.kind !== 'decide') return moved
    const cases = moved.cases.map(c => {
      const condition = follow(c.condition)
      return condition === c.condition ? c : { ...c, condition }
    })
    return cases.every((c, j) => c === moved.cases[j]) ? moved : { kind: 'decide', cases }
  }
  return steps.map(step => {
    const condition = follow(step.condition)
    const next = followNext(step.next)
    if (condition === step.condition && next === step.next) return step
    return { ...step, condition, next }
  })
}

// The YAML writer.

// JSON leaves these characters raw, and a YAML parser does not read them back
// as written: DEL and the C1 controls are not allowed in a YAML stream, U+0085,
// U+2028 and U+2029 are line breaks in YAML 1.1 (PyYAML folds U+0085 into a
// space), and U+FEFF, U+FFFE and U+FFFF are special. A \u escape means the same
// thing in JSON and in YAML, so escaping them keeps the literal valid JSON.
const YAML_UNSAFE = /[\u007f-\u009f\u2028\u2029\ufeff\ufffe\uffff]/g

/** A string as a JSON string literal that YAML reads back unchanged. */
export function quote(value: string): string {
  return JSON.stringify(value).replace(
    YAML_UNSAFE,
    ch => `\\u${ch.charCodeAt(0).toString(16).padStart(4, '0')}`,
  )
}

const INT_RE = /^\s*([+-]?)(\d+)\s*$/

/** The decimal text of a whole number, or null when `text` is not one. */
export function intText(text: string): string | null {
  const m = INT_RE.exec(text)
  if (!m) return null
  const n = Number.parseInt(`${m[1]}${m[2]}`, 10)
  return Number.isSafeInteger(n) ? String(n) : null
}

/** A non-negative whole number, as the decimal text to write, or null. */
function retriesText(text: string): string | null {
  const t = intText(text)
  return t !== null && !t.startsWith('-') ? t : null
}

function defaultScalar(input: BuilderInput, value: string): string {
  if (input.type === 'int') return intText(value) ?? quote(value)
  if (input.type === 'bool' && (value === 'true' || value === 'false')) return value
  return quote(value)
}

/**
 * The YAML file for a builder workflow.
 *
 * Key order: the workflow writes version, name, description, mode, inputs,
 * steps. An input writes type, then required only when true, then default only
 * when set. A step writes id, when (only when set), provider, agent, call
 * (always), params (only when there are any), prompt, output_schema (only when
 * the step has answer fields), next (always), retries (only when set),
 * on_failure (only when set). Params are the declared ones that have a value,
 * in declaration order, then the free-form rows (writtenParams). An empty
 * declared param is left out. An output_schema lists every answer field under
 * `required`.
 *
 * `version` comes first, because the format decides how the rest is read. Every
 * step writes `next`, since written empty (end the run) and left out (an error)
 * are different to the server.
 *
 * A value that fails `validateBuilder` is still written, as a quoted string,
 * so the preview always shows something. Save is blocked until it is fixed.
 */
export function toYaml(wf: BuilderWorkflow): string {
  const lines: string[] = []
  const field = (indent: string, key: string, scalar: string) => lines.push(`${indent}${quote(key)}: ${scalar}`)
  const list = (items: string[]) => `[${items.join(', ')}]`

  lines.push(`${quote('version')}: ${FORMAT_VERSION}`)
  field('', 'name', quote(wf.name))
  field('', 'description', quote(wf.description))
  field('', 'mode', quote('sequential'))

  if (wf.inputs.length === 0) {
    field('', 'inputs', '{}')
  } else {
    lines.push(`${quote('inputs')}:`)
    for (const input of wf.inputs) {
      lines.push(`  ${quote(input.name)}:`)
      field('    ', 'type', quote(input.type))
      if (input.required) field('    ', 'required', 'true')
      if (input.default !== null) field('    ', 'default', defaultScalar(input, input.default))
    }
  }

  if (wf.steps.length === 0) {
    field('', 'steps', '[]')
  } else {
    lines.push(`${quote('steps')}:`)
    wf.steps.forEach((step, i) => {
      field('  - ', 'id', quote(step.id))
      if (step.condition) {
        const type = findAnswerField(wf.steps, i, step.condition)?.type ?? null
        field('    ', 'when', quote(conditionText(step.condition, type)))
      }
      field('    ', 'provider', quote(step.provider))
      field('    ', 'agent', quote(step.agent))
      field('    ', 'call', quote(step.call))
      const params = writtenParams(step)
      if (params.length > 0) {
        lines.push(`    ${quote('params')}:`)
        for (const p of params) field('      ', p.key, quote(p.value))
      }
      field('    ', 'prompt', quote(step.prompt))
      if (step.answer.length > 0) {
        lines.push(`    ${quote('output_schema')}:`)
        field('      ', 'type', quote('object'))
        lines.push(`      ${quote('properties')}:`)
        for (const answer of step.answer) {
          lines.push(`        ${quote(answer.name)}:`)
          field('          ', 'type', quote(answer.type))
          const values = allowedValues(answer)
          if (values.length > 0) {
            const scalars = answer.type === 'integer' ? values.map(v => intText(v) ?? quote(v)) : values.map(quote)
            field('          ', 'enum', list(scalars))
          }
        }
        field('      ', 'required', list(step.answer.map(a => quote(a.name))))
      }
      // `next`: a step id, nothing after the colon to end the run, or a list of cases.
      if (step.next.kind === 'step') {
        field('    ', 'next', quote(step.next.to))
      } else if (step.next.kind === 'end') {
        lines.push(`    ${quote('next')}:`)
      } else {
        lines.push(`    ${quote('next')}:`)
        for (const c of step.next.cases) {
          const target = c.to === '' ? '' : ` ${quote(c.to)}`
          if (c.condition === null) {
            lines.push(`      - ${quote('else')}:${target}`)
            continue
          }
          const type = findCaseField(wf.steps, i, c.condition)?.type ?? null
          lines.push(`      - ${quote('when')}: ${quote(conditionText(c.condition, type))}`)
          lines.push(`        ${quote('to')}:${target}`)
        }
      }
      if (step.retries.trim() !== '') field('    ', 'retries', retriesText(step.retries) ?? quote(step.retries))
      if (step.onFailure !== '') field('    ', 'on_failure', quote(step.onFailure))
    })
  }

  return `${lines.join('\n')}\n`
}

// GET /workflows/{name} to builder state.

/**
 * Step fields the builder cannot show. A workflow that sets one is not editable here.
 * output_schema and when are shown, in the shapes `readAnswer` and `readCondition` read,
 * and block only in any other shape.
 */
export const BLOCKING_STEP_FIELDS = [
  'engine',
  'until',
  'max_iterations',
  'on_stall',
  'on_no_progress',
] as const

const BUILDER_STEP_FIELDS = new Set([
  'id',
  'provider',
  'agent',
  'prompt',
  'call',
  'params',
  'retries',
  'on_failure',
  'output_schema',
  'when',
  'next',
])
const BLOCKING_FIELD_SET = new Set<string>(BLOCKING_STEP_FIELDS)
const INPUT_FIELDS = new Set(['type', 'required', 'default'])
const ANSWER_SCHEMA_KEYS = new Set(['type', 'properties', 'required'])
const ANSWER_FIELD_KEYS = new Set(['type', 'enum'])

/**
 * The answer fields of an output_schema, or null when the builder cannot show it
 * without losing data. It shows an object of 1 to MAX_ANSWER_FIELDS fields, all
 * listed under `required`, each with one type (string, integer or boolean) and an
 * optional `enum` that the comma-separated text can hold: strings with no comma and
 * no space at either end, or whole numbers, with no repeats.
 */
export function readAnswer(schema: unknown): AnswerField[] | null {
  if (!schema || typeof schema !== 'object' || Array.isArray(schema)) return null
  const s = schema as Record<string, unknown>
  if (Object.keys(s).some(k => !ANSWER_SCHEMA_KEYS.has(k)) || s.type !== 'object') return null
  const properties = s.properties
  if (!properties || typeof properties !== 'object' || Array.isArray(properties)) return null
  const entries = Object.entries(properties as Record<string, unknown>)
  if (entries.length === 0 || entries.length > MAX_ANSWER_FIELDS) return null
  const required = Array.isArray(s.required) ? s.required : null
  if (!required || required.length !== entries.length || !entries.every(([name]) => required.includes(name))) return null
  const fields: AnswerField[] = []
  for (const [name, raw] of entries) {
    if (!NAME_RE.test(name) || !raw || typeof raw !== 'object' || Array.isArray(raw)) return null
    const decl = raw as Record<string, unknown>
    if (Object.keys(decl).some(k => !ANSWER_FIELD_KEYS.has(k))) return null
    const type = decl.type
    if (type !== 'string' && type !== 'integer' && type !== 'boolean') return null
    let allowed = ''
    if (decl.enum !== undefined) {
      if (type === 'boolean' || !Array.isArray(decl.enum) || decl.enum.length === 0 || decl.enum.length > MAX_ENUM_VALUES) return null
      const texts: string[] = []
      for (const v of decl.enum) {
        if (type === 'string' && typeof v === 'string' && v !== '' && v === v.trim() && !v.includes(',')) texts.push(v)
        else if (type === 'integer' && typeof v === 'number' && Number.isSafeInteger(v)) texts.push(String(v))
        else return null
      }
      if (new Set(texts).size !== texts.length) return null
      allowed = texts.join(', ')
    }
    fields.push({ name, type, allowed })
  }
  return fields
}

/** The condition grammar, as `models/workflow.py` parses it: one comparison, nothing else. */
const CONDITION_RE =
  /^\s*steps\.([A-Za-z0-9_-]+)\.output\.([A-Za-z0-9_-]+)(?:\s*(==|!=|>=|<=|>|<)\s*|\s+(!?contains)\s+)('[^'\n]*'|"[^"\n]*"|-?[0-9]{1,18}|true|false)\s*$/

/** A `when` text as builder state, or null when it is not one comparison the grammar accepts. */
export function readCondition(text: unknown): BuilderCondition | null {
  if (typeof text !== 'string') return null
  const m = CONDITION_RE.exec(text)
  if (!m) return null
  const literal = m[5]
  const quoted = literal.startsWith("'") || literal.startsWith('"')
  return { stepId: m[1], field: m[2], op: (m[3] ?? m[4]) as ConditionOp, value: quoted ? literal.slice(1, -1) : literal }
}

const NEXT_CASE_KEYS = new Set(['when', 'to', 'else'])

/**
 * A step's `next` as builder state, or null when the builder cannot show it
 * without losing data.
 *
 * A step id string goes to that step; null or absent ends the run; a list is a
 * decision, one case per entry. A case with a `when` the condition grammar
 * accepts goes to its `to`, and a case with no `when` is the "Otherwise" case,
 * which goes to its `else`. A target written empty (null) ends the run. The
 * server has already validated the file, so this only has to recognise the
 * shapes the builder's controls can edit.
 */
export function readNext(raw: unknown): BuilderNext | null {
  if (raw === null || raw === undefined) return { kind: 'end' }
  if (typeof raw === 'string') return raw === '' ? { kind: 'end' } : { kind: 'step', to: raw }
  if (!Array.isArray(raw) || raw.length === 0) return null
  const cases: BuilderNextCase[] = []
  for (const entry of raw) {
    if (!entry || typeof entry !== 'object' || Array.isArray(entry)) return null
    const row = entry as Record<string, unknown>
    if (Object.keys(row).some(k => !NEXT_CASE_KEYS.has(k))) return null
    if (!isSet(row.when)) {
      if (isSet(row.to)) return null
      if (row.else !== null && typeof row.else !== 'string' && row.else !== undefined) return null
      cases.push({ condition: null, to: typeof row.else === 'string' ? row.else : '' })
      continue
    }
    const condition = readCondition(row.when)
    if (!condition || isSet(row.else)) return null
    if (row.to !== null && typeof row.to !== 'string' && row.to !== undefined) return null
    cases.push({ condition, to: typeof row.to === 'string' ? row.to : '' })
  }
  // Only the last case may be the "Otherwise" one; the builder has no control for another shape.
  if (cases.slice(0, -1).some(c => c.condition === null)) return null
  return { kind: 'decide', cases }
}

export type FromSpecResult =
  | { ok: true; workflow: BuilderWorkflow }
  | { ok: false; blocking: string[] }

const isSet = (value: unknown) => value !== null && value !== undefined

/**
 * Builder state for a workflow, from the JSON `GET /workflows/{name}` returns.
 *
 * Regenerating the file must not lose data, so a workflow the builder cannot
 * represent comes back as `{ok: false, blocking}`, naming each field that
 * blocks editing: a Python workflow, a mode other than sequential, or a step
 * field the builder has no control for. A step or input field this client does
 * not know about blocks too, for the same reason.
 */
export function fromSpec(spec: WorkflowSpec): FromSpecResult {
  const path = typeof spec.path === 'string' ? spec.path : ''
  if (/\.py$/i.test(path)) return { ok: false, blocking: ['Python workflow (edit the .py file)'] }
  if (!Array.isArray(spec.steps)) return { ok: false, blocking: ['steps (not a list)'] }

  const blocking: string[] = []
  if (isSet(spec.mode) && spec.mode !== 'sequential') blocking.push(`mode: ${String(spec.mode)}`)

  const inputs: BuilderInput[] = []
  for (const [name, raw] of Object.entries(spec.inputs ?? {})) {
    const decl = (raw ?? {}) as WorkflowInputDecl & Record<string, unknown>
    for (const [key, value] of Object.entries(decl)) {
      if (!INPUT_FIELDS.has(key) && isSet(value)) blocking.push(`input '${name}': ${key}`)
    }
    if (!(INPUT_TYPES as readonly string[]).includes(decl.type)) {
      blocking.push(`input '${name}': type ${String(decl.type)}`)
      continue
    }
    inputs.push({
      name,
      type: decl.type,
      required: decl.required === true,
      default: isSet(decl.default) ? String(decl.default) : null,
    })
  }

  const steps: BuilderStep[] = []
  spec.steps.forEach((raw: WorkflowSpecStep, i) => {
    const label = `step '${typeof raw?.id === 'string' ? raw.id : i + 1}'`
    for (const [key, value] of Object.entries(raw ?? {})) {
      if (BLOCKING_FIELD_SET.has(key) || !BUILDER_STEP_FIELDS.has(key)) {
        if (isSet(value)) blocking.push(`${label}: ${key}`)
      }
    }
    const call = raw?.call ?? 'handoff'
    if (!STEP_CALLS.includes(call)) blocking.push(`${label}: call ${String(call)}`)
    const onFailure = raw?.on_failure ?? ''
    if (onFailure !== '' && onFailure !== 'halt' && onFailure !== 'continue') {
      blocking.push(`${label}: on_failure ${String(onFailure)}`)
    }
    const answer = isSet(raw?.output_schema) ? readAnswer(raw.output_schema) : []
    if (answer === null) blocking.push(`${label}: output_schema`)
    const condition = isSet(raw?.when) ? readCondition(raw.when) : null
    if (isSet(raw?.when) && condition === null) blocking.push(`${label}: when`)
    // A spec from this server is always in the current format, so `next` is set.
    // Data written before the format existed reads as "ends the run".
    const next = readNext(raw?.next)
    if (next === null) blocking.push(`${label}: next`)
    steps.push({
      id: String(raw?.id ?? ''),
      provider: String(raw?.provider ?? ''),
      agent: String(raw?.agent ?? ''),
      call: STEP_CALLS.includes(call) ? call : 'handoff',
      // The declaration is read later, so every param starts as a free-form row.
      params: Object.entries(raw?.params ?? {}).map(([key, value]) => ({ key, value: String(value) })),
      declared: { status: 'unknown' },
      prompt: String(raw?.prompt ?? ''),
      retries: isSet(raw?.retries) ? String(raw.retries) : '',
      onFailure: onFailure === 'halt' || onFailure === 'continue' ? onFailure : '',
      answer: answer ?? [],
      condition,
      next: next ?? { kind: 'end' },
    })
  })

  if (blocking.length > 0) return { ok: false, blocking }
  return {
    ok: true,
    workflow: {
      name: String(spec.name ?? ''),
      description: typeof spec.description === 'string' ? spec.description : '',
      inputs,
      steps,
    },
  }
}

// Client-side checks.

/**
 * Errors keyed by field path: `name`, `steps`, `inputs.<i>.name`,
 * `inputs.<i>.default`, `steps.<i>.id`, `steps.<i>.provider`,
 * `steps.<i>.agent`, `steps.<i>.prompt`, `steps.<i>.retries`,
 * `steps.<i>.params`, `steps.<i>.params.<j>.key`,
 * `steps.<i>.params.<j>.value`, `steps.<i>.declared.<k>`, `steps.<i>.answer`,
 * `steps.<i>.answer.<j>.name`, `steps.<i>.answer.<j>.allowed`,
 * `steps.<i>.condition.field`, `steps.<i>.condition.op`,
 * `steps.<i>.condition.value`, `steps.<i>.next` and, for one case of a
 * decision, `steps.<i>.next.<j>.field`, `.op`, `.value` and `.to`. Indexes are
 * 0-based. `<k>` is the param's place in the profile's declaration.
 */
export type BuilderErrors = Record<string, string>

const NAME_HINT = 'Use 1 to 64 letters, digits, "_" or "-".'

export const PLACEHOLDER_MESSAGE =
  'Param values are fixed when you build the workflow, so {{...}} placeholders are not allowed.'

function nameError(value: string, what: string): string | null {
  if (value === '') return `Enter ${what}.`
  return NAME_RE.test(value) ? null : NAME_HINT
}

/** The checks every param value gets, declared or free-form. */
function paramValueError(value: string): string | null {
  if (LINE_BREAK_RE.test(value)) return 'A param value cannot contain a line break.'
  // Count code points, as the server does, not UTF-16 units.
  if ([...value].length > MAX_PARAM_VALUE_CHARS) return `A param value can have at most ${MAX_PARAM_VALUE_CHARS} characters.`
  if (PLACEHOLDER_RE.test(value)) return PLACEHOLDER_MESSAGE
  return null
}

function listValues(values: string[]): string {
  return values.length > MAX_LISTED_VALUES
    ? `${values.slice(0, MAX_LISTED_VALUES).join(', ')}, ...`
    : `${values.join(', ')}.`
}

/** A declared param's value against its declaration. An empty value is missing. */
function declaredValueError(param: DeclaredParam, value: string): string | null {
  if (value === '') return param.required ? 'Required.' : null
  const general = paramValueError(value)
  if (general) return general
  if (param.enum) return param.enum.includes(value) ? null : `Use one of: ${listValues(param.enum)}`
  if (param.type === 'int' && !PARAM_INT_RE.test(value)) return 'Use a whole number, up to 18 digits.'
  if (param.type === 'bool' && value !== 'true' && value !== 'false') return 'Use true or false.'
  return null
}

/** Indexes of entries whose key repeats an earlier entry's key. */
function repeats(keys: string[]): Set<number> {
  const seen = new Set<string>()
  const out = new Set<number>()
  keys.forEach((key, i) => {
    if (key !== '' && seen.has(key)) out.add(i)
    seen.add(key)
  })
  return out
}

/** The allowed values of an answer field against its type. */
function allowedError(field: AnswerField): string | null {
  const values = allowedValues(field)
  if (values.length === 0) return null
  if (values.length > MAX_ENUM_VALUES) return `List at most ${MAX_ENUM_VALUES} values.`
  if (field.type === 'integer' && values.some(v => !PARAM_INT_RE.test(v) || intText(v) === null)) {
    return 'Use whole numbers, separated by commas.'
  }
  const normal = field.type === 'integer' ? values.map(v => intText(v) ?? v) : values
  return new Set(normal).size === normal.length ? null : 'List each value once.'
}

/**
 * Text for a match that ignores case. Upper case, then lower case, comes closer to the
 * server's `casefold` than lower case alone: "ß" folds to "ss", so "STRASSE" matches "Straße".
 */
const fold = (text: string) => text.toUpperCase().toLowerCase()

/**
 * A condition's errors, keyed `field`, `op` and `value`, read against the names
 * it may read: the earlier steps' answers for a `when`, and those plus the
 * step's own for a `next` case (`where`).
 */
function conditionErrors(
  steps: BuilderStep[],
  index: number,
  condition: BuilderCondition,
  where: 'when' | 'case' = 'when',
): Record<string, string> {
  const names = where === 'case' ? namesAt(steps, index) : namesBefore(steps, index)
  const reach = where === 'case' ? 'this step or an earlier step' : 'an earlier step'
  if (condition.stepId === '' || condition.field === '') return { field: `Pick a name ${reach} returns.` }
  const source = matchIn(names, condition)
  if (!source) {
    return { field: where === 'case' ? 'Nothing this step can read returns this name. Pick another.' : 'No earlier step returns this name. Pick another.' }
  }
  const out: Record<string, string> = {}
  const values = allowedValues(source)
  const value = condition.value
  if (isTextOp(condition.op)) {
    if (source.type !== 'string') return { op: `${CONDITION_OP_LABELS[condition.op]} works on text only.` }
    if (value === '') out.value = 'Enter the text to look for.'
    else if (value.includes("'") && value.includes('"')) out.value = 'The text cannot hold both \' and ".'
    else if (values.length > 0 && !values.some(v => fold(v).includes(fold(value)))) {
      out.value = 'None of the allowed values holds this text.'
    }
    return out
  }
  if (isNumericOp(condition.op)) {
    if (source.type !== 'integer') return { op: `${CONDITION_OP_LABELS[condition.op]} works on whole numbers only.` }
    // The server's grammar: an optional minus and 1 to 18 digits. "+5" or "05.0" would be refused there.
    if (!PARAM_INT_RE.test(value.trim())) out.value = 'Use a whole number, up to 18 digits.'
    return out
  }
  if (source.type === 'boolean') {
    if (value !== 'true' && value !== 'false') out.value = 'Pick true or false.'
  } else if (source.type === 'integer') {
    if (!PARAM_INT_RE.test(value.trim())) out.value = 'Use a whole number, up to 18 digits.'
    else if (values.length > 0 && !values.map(v => intText(v) ?? v).includes(intText(value) ?? value.trim())) {
      out.value = `Use one of: ${listValues(values)}`
    }
  } else if (value === '') {
    out.value = 'Enter a value.'
  } else if (value.includes("'") && value.includes('"')) {
    out.value = 'The value cannot hold both \' and ".'
  } else if (values.length > 0 && !values.includes(value)) {
    out.value = `Use one of: ${listValues(values)}`
  }
  return out
}

/**
 * The checks the builder runs before it validates or saves. They mirror the
 * server's rules for names, step ids, params and retries, so an obvious mistake
 * shows next to its field instead of coming back as a 400. A step whose profile
 * declaration is known also gets the server's run-time profile check: each
 * required param has a value, and int, bool and enum values have the declared
 * form. The server stays the authority: it checks everything again.
 */
export function validateBuilder(wf: BuilderWorkflow): BuilderErrors {
  const errors: BuilderErrors = {}
  const put = (key: string, message: string | null) => {
    if (message) errors[key] = message
  }

  put('name', nameError(wf.name, 'a workflow name'))

  const repeatedInputs = repeats(wf.inputs.map(i => i.name))
  wf.inputs.forEach((input, i) => {
    put(`inputs.${i}.name`, nameError(input.name, 'an input name') ?? (repeatedInputs.has(i) ? 'Another input has this name.' : null))
    if (input.default === null) return
    if (input.type === 'int' && intText(input.default) === null) put(`inputs.${i}.default`, 'The default must be a whole number.')
    if (input.type === 'bool' && input.default !== 'true' && input.default !== 'false') put(`inputs.${i}.default`, 'The default must be true or false.')
  })

  if (wf.steps.length === 0) put('steps', 'Add at least one step.')
  const repeatedSteps = repeats(wf.steps.map(s => s.id))
  const skippable = skippableSteps(wf.steps)
  wf.steps.forEach((step, i) => {
    const at = `steps.${i}`
    put(`${at}.id`, nameError(step.id, 'a step id') ?? (repeatedSteps.has(i) ? 'Another step has this id.' : null))
    if (step.provider.trim() === '') put(`${at}.provider`, 'Pick a provider.')
    if (step.agent.trim() === '') put(`${at}.agent`, 'Pick an agent profile.')
    if (step.prompt.trim() === '') put(`${at}.prompt`, 'Write a prompt.')
    if (step.retries.trim() !== '' && retriesText(step.retries) === null) put(`${at}.retries`, 'Use a whole number, 0 or more.')

    if (writtenParams(step).length > MAX_PARAMS) put(`${at}.params`, `A step can have at most ${MAX_PARAMS} params.`)
    const declared = step.declared.status === 'ready' ? step.declared : null
    declared?.params.forEach((param, k) => put(`${at}.declared.${k}`, declaredValueError(param, declared.values[k] ?? '')))
    const declaredNames = new Set(declared?.params.map(p => p.name) ?? [])
    const repeatedParams = repeats(step.params.map(p => p.key))
    step.params.forEach((param, j) => {
      const key =
        param.key === ''
          ? 'Enter a param name, or remove this row.'
          : !PARAM_KEY_RE.test(param.key)
            ? 'Start with a letter, then use up to 63 letters, digits, "_", "." or "-".'
            : declaredNames.has(param.key)
              ? 'The profile declares this param. Set it in its row above.'
              : repeatedParams.has(j)
                ? 'Another param has this name.'
                : null
      put(`${at}.params.${j}.key`, key)
      put(`${at}.params.${j}.value`, paramValueError(param.value))
    })

    if (step.answer.length > MAX_ANSWER_FIELDS) put(`${at}.answer`, `A step can return at most ${MAX_ANSWER_FIELDS} fields.`)
    const repeatedFields = repeats(step.answer.map(f => f.name))
    step.answer.forEach((field, j) => {
      const nameMessage =
        field.name === '' ? 'Enter a name, or remove this row.' : !NAME_RE.test(field.name) ? NAME_HINT : repeatedFields.has(j) ? 'Another field has this name.' : null
      put(`${at}.answer.${j}.name`, nameMessage)
      put(`${at}.answer.${j}.allowed`, allowedError(field))
    })
    if (step.condition) {
      for (const [key, message] of Object.entries(conditionErrors(wf.steps, i, step.condition))) put(`${at}.condition.${key}`, message)
    }
    for (const [key, message] of Object.entries(nextErrors(wf.steps, i, skippable))) put(`${at}.${key}`, message)
  })

  return errors
}

/**
 * The step a `next` target names, as an error or null: it must be a step that
 * exists and sits below this one, because `next` only points down the list.
 */
function targetError(steps: BuilderStep[], index: number, to: string): string | null {
  const at = steps.findIndex(s => s.id === to)
  if (at < 0) return 'No step has this id. Pick another.'
  if (at <= index) return 'Pick a step below this one.'
  return null
}

/**
 * A step's `next` errors, keyed `next` for the whole control and
 * `next.<j>.field`, `.op`, `.value` and `.to` for one case of a decision. The
 * server checks reachability and whether a decision covers every answer; this
 * only catches what the controls can show next to a field.
 */
function nextErrors(steps: BuilderStep[], index: number, skippable: ReadonlySet<string> = new Set()): Record<string, string> {
  const next = steps[index].next
  if (next.kind === 'end') return {}
  if (next.kind === 'step') {
    if (next.to === '') return { next: 'Pick a step, or end the run.' }
    const message = targetError(steps, index, next.to)
    return message ? { next: message } : {}
  }
  const out: Record<string, string> = {}
  if (next.cases.length === 0) return { next: 'Add a case, or choose another Then.' }
  if (steps[index].condition) out.next = 'A step that decides cannot also have a "Run this step" condition.'
  next.cases.forEach((c, j) => {
    if (c.condition === null) {
      if (j !== next.cases.length - 1) out[`next.${j}.field`] = 'Otherwise must be the last case.'
    } else {
      for (const [key, message] of Object.entries(conditionErrors(steps, index, c.condition, 'case'))) {
        out[`next.${j}.${key}`] = message
      }
    }
    if (c.to !== '') {
      const message = targetError(steps, index, c.to)
      if (message) out[`next.${j}.to`] = message
    }
  })
  if (!out.next) {
    const culprit = skippedReadBy(steps[index], skippable)
    if (culprit) out.next = `This decision needs an Otherwise, because step '${culprit}' can be skipped.`
  }
  return out
}

/**
 * The ids of the steps a run can skip, as the server's validate counts them: a
 * step with a "Run this step" condition, or one whose prompt reads the answer
 * of a step that can be skipped (the engine then skips it as upstream_skipped).
 * A step no path reaches is not counted.
 */
export function skippableSteps(steps: BuilderStep[]): Set<string> {
  const out = new Set<string>()
  let grew = true
  while (grew) {
    grew = false
    for (const step of steps) {
      if (out.has(step.id) || step.id === '') continue
      if (step.condition || promptStepRefs(step.prompt).some(ref => out.has(ref))) {
        out.add(step.id)
        grew = true
      }
    }
  }
  return out
}

/**
 * For a decision with no Otherwise: a step that can be skipped whose answer its
 * cases need, or null. That is the deciding step itself when its prompt reads a
 * skippable step (then the step it reads is named), or a step a case reads. A
 * skipped answer makes every case false, and with no Otherwise the run fails.
 */
function skippedReadBy(step: BuilderStep, skippable: ReadonlySet<string>): string | null {
  const next = step.next
  if (next.kind !== 'decide' || next.cases.length === 0) return null
  if (next.cases[next.cases.length - 1].condition === null) return null
  const upstream = promptStepRefs(step.prompt).find(ref => skippable.has(ref))
  if (upstream) return upstream
  for (const c of next.cases) {
    if (c.condition && skippable.has(c.condition.stepId)) return c.condition.stepId
  }
  return null
}

/** The errors under `prefix` (for example `steps.2`), with the prefix and its dot removed. */
export function errorsUnder(errors: BuilderErrors, prefix: string): BuilderErrors {
  const out: BuilderErrors = {}
  const lead = `${prefix}.`
  for (const [key, message] of Object.entries(errors)) {
    if (key.startsWith(lead)) out[key.slice(lead.length)] = message
  }
  return out
}
