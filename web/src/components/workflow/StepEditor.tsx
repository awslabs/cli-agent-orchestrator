// StepEditor: the fields of one step card in the workflow builder. The user
// finds an agent profile by search and uses it as is or clones it, picks the
// provider and the call type, fills the params, and writes the prompt.
// Retries and on_failure sit under Advanced.
//
// "Run this step" (on every step after the first) is Always, or Only if one
// name an earlier step returns matches a value: it writes the step's `when`.
// "Answer format" lists the names this step returns, each with a type and
// optional allowed values: it writes the step's output_schema.
//
// Params come in two parts. The params the profile declares each get a typed
// row, required ones first, under "Params from the profile". Free-form rows
// below hold every other name. Every value is fixed here and saved in the
// file, exactly as typed: a value that starts or ends with a space gets a
// warning, and is neither trimmed nor blocked.
//
// The editor is controlled. It reports changes as patches, so a late profile
// lookup merges into the newest step instead of overwriting edits made while
// it was in flight. It shows the errors it is given; validateBuilder computes
// them.

import { useEffect, useId, useState, type ReactNode } from 'react'
import { ChevronDown, ChevronRight, Copy, Loader2, Plus, Search, X } from 'lucide-react'
import { api, type ApiError, type ProfileSearchResult, type ProviderInfo } from '../../api'
import { useStore } from '../../store'
import { useGeneration } from '../../hooks/useGeneration'
import { ProfileEditorModal } from '../ProfileEditorModal'
import {
  ANSWER_TYPES,
  ANSWER_TYPE_LABELS,
  CONDITION_OP_LABELS,
  MAX_ANSWER_FIELDS,
  MAX_PARAMS,
  STEP_CALLS,
  allowedValues,
  applyDeclaredParams,
  conditionOps,
  isNumericOp,
  dropDeclaredParams,
  exampleAnswer,
  firstConditionValue,
  isReservedCall,
  isTextOp,
  readDeclaredParams,
  writtenParams,
  type AnswerField,
  type AnswerType,
  type BuilderCondition,
  type BuilderErrors,
  type BuilderNext,
  type BuilderNextCase,
  type BuilderParam,
  type BuilderStep,
  type ConditionOp,
  type DeclaredParam,
  type OnFailure,
  type ReturnedName,
  type StepCall,
  type StepPatch,
} from './workflowYaml'

export const PROFILE_SEARCH_DEBOUNCE_MS = 250
const PROFILE_SEARCH_LIMIT = 8

export interface StepEditorProps {
  step: BuilderStep
  /** 0-based position. Labels read "Step 1". */
  index: number
  /** This step's errors, keyed as validateBuilder keys them under `steps.<i>`. */
  errors?: BuilderErrors
  /** Options for the provider select, from listProviders. Empty shows a text field instead. */
  providers: ProviderInfo[]
  /** The names earlier steps return (namesBefore), the choices for "Run this step". */
  earlier?: ReturnedName[]
  /** The names a `next` case may read (namesAt): this step's answer and the earlier steps'. */
  readable?: ReturnedName[]
  /** The ids of the steps below this one, the only places its `next` may go. */
  below?: string[]
  /** A patch, or a function of the newest step that returns one. */
  onChange: (patch: StepPatch) => void
}

type Lookup = 'idle' | 'loading' | 'from-profile' | 'no-provider' | 'error'

const LOOKUP_HINTS: Partial<Record<Lookup, string>> = {
  'from-profile': 'From the profile.',
  'no-provider': 'This profile names no provider. Pick one.',
  error: 'Could not read the profile. Pick a provider.',
}

const CALL_LABELS: Record<StepCall, string> = {
  handoff: 'handoff',
  assign: 'assign (not built yet)',
  send_message: 'send_message (not built yet)',
}

const CALL_HINTS: Record<StepCall, string> = {
  handoff: 'Starts the agent, sends the prompt and waits for the answer.',
  assign: 'Starts the agent and moves on without waiting.',
  send_message: 'Sends the prompt to an agent that an earlier step started.',
}

const fieldBase = (invalid: boolean, width: string) =>
  `${width} rounded-lg border bg-gray-900 py-1.5 text-sm text-gray-200 placeholder-gray-600 focus:outline-hidden focus:border-emerald-600 ${
    invalid ? 'border-red-700' : 'border-gray-700'
  }`

/**
 * A text field's classes. `width` replaces the full width for a field that
 * shares a row; passing both a width and w-full lets w-full win.
 */
const fieldClass = (invalid: boolean, width = 'w-full') => `px-2 ${fieldBase(invalid, width)}`

/** A select's classes: the right padding leaves room for the chevron index.css draws. */
const selectClass = (invalid: boolean, width = 'w-full') => `pl-2 pr-8 ${fieldBase(invalid, width)}`

/**
 * The grid of the declared param rows. The name column is as wide as the
 * longest name, up to 15rem, so the controls all start in the same place.
 */
const DECLARED_GRID = 'grid grid-cols-[fit-content(15rem)_minmax(0,1fr)] items-start gap-x-3 gap-y-1.5'

function FieldError({ message }: { message?: string }) {
  if (!message) return null
  return <p className="mt-0.5 text-xs text-red-400">{message}</p>
}

/**
 * A warning for a param value that starts or ends with a space, or null. The
 * value is saved exactly as typed, spaces included, so the warning only points
 * them out; it never trims the value and never blocks saving. Any whitespace
 * counts, because a tab or a non-breaking space pasted from a document is just
 * as hard to see.
 */
export function paramSpaceWarning(value: string): string | null {
  const starts = /^\s/.test(value)
  const ends = /\s$/.test(value)
  if (starts && ends) return 'This value starts and ends with a space.'
  if (starts) return 'This value starts with a space.'
  if (ends) return 'This value ends with a space.'
  return null
}

function SpaceWarning({ id, message }: { id: string; message: string | null }) {
  if (!message) return null
  return <p id={id} className="mt-0.5 text-xs text-amber-300" data-testid="param-space-warning">{message}</p>
}

/** The placeholder of a declared param's text field: its default, or a hint at its type. */
function declaredPlaceholder(param: DeclaredParam): string {
  if (param.default !== null) return `default: ${param.default}`
  return param.type === 'int' ? 'a whole number' : 'value'
}

/**
 * A param name with a soft line break after each _ . and -. The name column
 * grows to fit the longest name, up to a limit; a longer name then wraps
 * between its words, as in partition_key_ / value, and never mid-word.
 */
export function breakableName(name: string): ReactNode[] {
  return name.split(/(?<=[_.-])/).flatMap((part, i) => (i === 0 ? [part] : [<wbr key={i} />, part]))
}

/**
 * One typed row for a param the profile declares: its name, marked * when
 * required, its control and its description. An enum or a bool is a select,
 * with an empty choice only when the param is optional. An int or a string is
 * a text field, and the value stays text.
 *
 * The row is two cells of the grid DECLARED_GRID sets up, so every row's
 * control starts at the same place, after the longest name.
 */
function DeclaredParamRow({ param, value, error, label, descriptionId, onChange }: {
  param: DeclaredParam
  value: string
  error?: string
  label: string
  descriptionId: string
  onChange: (value: string) => void
}) {
  const warning = paramSpaceWarning(value)
  const warningId = `${descriptionId}-space`
  const describedBy = [param.description ? descriptionId : null, warning ? warningId : null].filter(Boolean).join(' ')
  const common = {
    'aria-label': label,
    'aria-invalid': !!error,
    'aria-required': param.required || undefined,
    'aria-describedby': describedBy || undefined,
  }
  const choices = param.enum ?? (param.type === 'bool' ? ['true', 'false'] : null)
  // A value from the file that is not a choice stays visible, so its error makes sense.
  const shown = choices && value !== '' && !choices.includes(value) ? [value, ...choices] : choices
  const control = shown ? (
    <select {...common} value={value} onChange={e => onChange(e.target.value)} className={selectClass(!!error)}>
      {!param.required && <option value="">{param.default !== null ? `not set (default: ${param.default})` : 'not set'}</option>}
      {param.required && value === '' && <option value="" disabled>Pick a value</option>}
      {shown.map(c => <option key={c} value={c}>{c}</option>)}
    </select>
  ) : (
    <input
      {...common}
      inputMode={param.type === 'int' ? 'numeric' : undefined}
      value={value}
      onChange={e => onChange(e.target.value)}
      placeholder={declaredPlaceholder(param)}
      spellCheck={false}
      className={fieldClass(!!error)}
    />
  )
  return (
    <div className="contents" data-testid="declared-param" data-name={param.name}>
      <span className="pt-1.5 font-mono text-sm text-gray-200 [overflow-wrap:anywhere]">
        {breakableName(param.name)}
        {param.required && <span aria-hidden="true" className="ml-0.5 text-red-400">*</span>}
      </span>
      <div className="min-w-0">
        {control}
        {param.description && <p id={descriptionId} className="mt-0.5 text-[11px] text-gray-500">{param.description}</p>}
        <SpaceWarning id={warningId} message={warning} />
        <FieldError message={error} />
      </div>
    </div>
  )
}

/** The value that still fits a condition after its name or comparison changes, else the name's first value. */
function fitValue(field: AnswerField, op: ConditionOp, value: string): string {
  if (field.type === 'boolean') return value === 'true' || value === 'false' ? value : 'true'
  const allowed = allowedValues(field)
  if (!isTextOp(op) && !isNumericOp(op) && allowed.length > 0) return allowed.includes(value) ? value : allowed[0]
  return value
}

const nameKey = (stepId: string, field: string) => `${stepId}.${field}`

/**
 * A first condition over `names`: the first name of the nearest step that
 * returns something, since a branch most often reads the step just before it
 * (and a decision its own step). Null when nothing returns a name, so the
 * caller offers a blank condition for the form to ask about.
 */
export function firstCondition(names: ReturnedName[]): BuilderCondition | null {
  const last = names[names.length - 1]
  if (!last) return null
  const first = names.find(e => e.stepId === last.stepId) ?? last
  return { stepId: first.stepId, field: first.field.name, op: '==', value: firstConditionValue(first.field) }
}

/** The names, grouped by the step that returns them, in their order. */
function groupNames(names: ReturnedName[]): { stepId: string; names: ReturnedName[] }[] {
  const groups: { stepId: string; names: ReturnedName[] }[] = []
  for (const name of names) {
    const last = groups[groups.length - 1]
    if (last && last.stepId === name.stepId) last.names.push(name)
    else groups.push({ stepId: name.stepId, names: [name] })
  }
  return groups
}

/**
 * The three controls of one comparison: the name it reads, the comparison, and
 * the value. The comparisons and the value control follow the picked name's
 * type: text offers contains, and allowed values, or true and false, come as a
 * list. A name nothing returns stays visible, so its error makes sense.
 *
 * Shared by "Run this step" (a `when`) and each case of "Then ... Decide" (a
 * `next` case), which differ only in their labels and which names they offer.
 */
function ConditionFields({ condition, names, labels, errors, onChange }: {
  condition: BuilderCondition
  names: ReturnedName[]
  labels: { name: string; op: string; value: string }
  errors: { field?: string; op?: string; value?: string }
  /** Given the newest condition, the one to replace it with. */
  onChange: (update: (current: BuilderCondition) => BuilderCondition) => void
}) {
  const picked = names.find(e => e.stepId === condition.stepId && e.field.name === condition.field) ?? null
  const type: AnswerType | null = picked?.field.type ?? null
  const values = picked ? allowedValues(picked.field) : []
  const pick = (key: string) => {
    const name = names.find(e => nameKey(e.stepId, e.field.name) === key)
    if (!name) return
    onChange(current => {
      const op = conditionOps(name.field.type).includes(current.op) ? current.op : '=='
      return { stepId: name.stepId, field: name.field.name, op, value: fitValue(name.field, op, current.value) }
    })
  }
  const setOp = (op: ConditionOp) =>
    onChange(current => ({ ...current, op, value: picked ? fitValue(picked.field, op, current.value) : current.value }))
  const setValue = (value: string) => onChange(current => ({ ...current, value }))

  const groups = groupNames(names)
  const choices =
    type === 'boolean'
      ? ['true', 'false']
      : !isTextOp(condition.op) && !isNumericOp(condition.op) && values.length > 0
        ? values
        : null
  const ops = conditionOps(type ?? 'string')

  return (
    <>
      <select
        aria-label={labels.name}
        aria-invalid={!!errors.field}
        value={nameKey(condition.stepId, condition.field)}
        onChange={e => pick(e.target.value)}
        className={`font-mono ${selectClass(!!errors.field, 'w-auto max-w-[16rem]')}`}
      >
        {!picked && (
          <option value={nameKey(condition.stepId, condition.field)}>
            {condition.stepId && condition.field ? `${condition.stepId} › ${condition.field}` : 'Pick a name'}
          </option>
        )}
        {groups.map((g, k) => (
          <optgroup key={`${g.stepId}-${k}`} label={`${g.stepId} returns`}>
            {g.names.map(name => (
              <option key={name.field.name} value={nameKey(name.stepId, name.field.name)}>
                {`${name.stepId} › ${name.field.name}`}
              </option>
            ))}
          </optgroup>
        ))}
      </select>
      <select
        aria-label={labels.op}
        aria-invalid={!!errors.op}
        value={condition.op}
        onChange={e => setOp(e.target.value as ConditionOp)}
        className={selectClass(!!errors.op, 'w-auto')}
      >
        {(ops.includes(condition.op) ? ops : [...ops, condition.op]).map(op => (
          <option key={op} value={op}>{CONDITION_OP_LABELS[op]}</option>
        ))}
      </select>
      {choices ? (
        <select
          aria-label={labels.value}
          aria-invalid={!!errors.value}
          value={condition.value}
          onChange={e => setValue(e.target.value)}
          className={`min-w-[8rem] flex-1 font-mono ${selectClass(!!errors.value, '')}`}
        >
          {!choices.includes(condition.value) && <option value={condition.value}>{condition.value || 'Pick a value'}</option>}
          {choices.map(v => <option key={v} value={v}>{v}</option>)}
        </select>
      ) : (
        <input
          aria-label={labels.value}
          aria-invalid={!!errors.value}
          value={condition.value}
          onChange={e => setValue(e.target.value)}
          inputMode={type === 'integer' ? 'numeric' : undefined}
          placeholder={isTextOp(condition.op) ? 'text to look for' : type === 'integer' ? 'a whole number' : 'value'}
          spellCheck={false}
          className={`min-w-[8rem] flex-1 font-mono ${fieldClass(!!errors.value, '')}`}
        />
      )}
    </>
  )
}

/**
 * "Run this step": Always, or Only if one name an earlier step returns matches a
 * value.
 */
function RunThisStep({ n, condition, earlier, errors, onChange }: {
  n: number
  condition: BuilderCondition | null
  earlier: ReturnedName[]
  errors: BuilderErrors
  onChange: (patch: StepPatch) => void
}) {
  const picked = condition ? (earlier.find(e => e.stepId === condition.stepId && e.field.name === condition.field) ?? null) : null
  const type: AnswerType | null = picked?.field.type ?? null
  const values = picked ? allowedValues(picked.field) : []

  const turnOn = () => onChange({ condition: firstCondition(earlier) })
  const fieldError = errors['condition.field']
  const opError = errors['condition.op']
  const valueError = errors['condition.value']

  const hint = !condition
    ? earlier.length === 0
      ? 'Only if needs an earlier step with an answer format.'
      : 'Runs every time.'
    : isTextOp(condition.op)
      ? 'Decided when the run reaches this step. The match ignores case. If it does not match, the step is skipped, and the run page says why.'
      : type === 'string' && values.length === 0
        ? 'An agent rarely writes the same words twice. Use contains, or give the field allowed values.'
        : 'Decided when the run reaches this step. If it does not match, the step is skipped, and the run page says why.'

  return (
    <div data-testid={`step-${n}-run`}>
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-xs text-gray-400">Run this step</span>
        <select
          aria-label={`When step ${n} runs`}
          value={condition ? 'if' : 'always'}
          onChange={e => (e.target.value === 'if' ? turnOn() : onChange({ condition: null }))}
          className={selectClass(false, 'w-auto')}
        >
          <option value="always">Always</option>
          <option value="if" disabled={earlier.length === 0 && !condition}>Only if</option>
        </select>
        {condition && (
          <ConditionFields
            condition={condition}
            names={earlier}
            labels={{ name: `What step ${n} checks`, op: `How step ${n} compares`, value: `Value step ${n} compares with` }}
            errors={{ field: fieldError, op: opError, value: valueError }}
            onChange={update => onChange(s => (s.condition ? { condition: update(s.condition) } : {}))}
          />
        )}
      </div>
      <p className="mt-1 text-[11px] text-gray-500" data-testid={`step-${n}-run-hint`}>{hint}</p>
      <FieldError message={fieldError} />
      <FieldError message={opError} />
      <FieldError message={valueError} />
    </div>
  )
}

/** A blank condition, for a case the form still has to be told about. */
const BLANK_CONDITION: BuilderCondition = { stepId: '', field: '', op: '==', value: '' }

/** The select of where a path goes: one of the steps below, or the end of the run. */
function GoesTo({ label, value, below, invalid, onChange, endLabel = 'End the run' }: {
  label: string
  value: string
  below: string[]
  invalid: boolean
  onChange: (to: string) => void
  endLabel?: string
}) {
  return (
    <select
      aria-label={label}
      aria-invalid={invalid}
      value={value}
      onChange={e => onChange(e.target.value)}
      className={`font-mono ${selectClass(invalid, 'w-auto max-w-[14rem]')}`}
    >
      <option value="">{endLabel}</option>
      {/* A target no step below carries stays visible, so its error makes sense. */}
      {value !== '' && !below.includes(value) && <option value={value}>{value}</option>}
      {below.map(id => <option key={id} value={id}>{id}</option>)}
    </select>
  )
}

/**
 * "Then": where the run goes after this step, written as its `next`. Three modes.
 *
 * - Go to a step: one of the steps below this one.
 * - End the run: nothing after it.
 * - Decide: one case per path, each a comparison and where it goes, then an
 *   Otherwise case for every other answer. The first case that holds wins, so
 *   the order of the cases matters. A case reads this step's own answer or an
 *   earlier step's, because a decision runs after its own step.
 *
 * `next` only points down the list, so a step with nothing below it can only
 * end the run.
 */
function ThenThisStep({ n, next, below, readable, hasCondition, errors, onChange }: {
  n: number
  next: BuilderNext
  /** The ids of the steps below this one, in order. */
  below: string[]
  /** The names a case may read: this step's answer and the earlier steps'. */
  readable: ReturnedName[]
  /** The step has a "Run this step" condition, which a decision cannot have. */
  hasCondition: boolean
  errors: BuilderErrors
  onChange: (patch: StepPatch) => void
}) {
  const cases = next.kind === 'decide' ? next.cases : []
  const otherwise = cases.length > 0 && cases[cases.length - 1].condition === null ? cases[cases.length - 1] : null
  const whenCases = otherwise ? cases.slice(0, -1) : cases

  const setMode = (mode: BuilderNext['kind']) => {
    if (mode === 'end') return onChange({ next: { kind: 'end' } })
    if (mode === 'step') return onChange({ next: { kind: 'step', to: below[0] ?? '' } })
    onChange({
      next: {
        kind: 'decide',
        cases: [
          { condition: firstCondition(readable) ?? BLANK_CONDITION, to: below[0] ?? '' },
          { condition: null, to: below[1] ?? '' },
        ],
      },
    })
  }
  const setCases = (update: (current: BuilderNextCase[]) => BuilderNextCase[]) =>
    onChange(s => (s.next.kind === 'decide' ? { next: { kind: 'decide', cases: update(s.next.cases) } } : {}))
  const setCase = (j: number, update: (c: BuilderNextCase) => BuilderNextCase) =>
    setCases(current => current.map((c, k) => (k === j ? update(c) : c)))
  const addCase = () =>
    setCases(current => {
      const added: BuilderNextCase = { condition: firstCondition(readable) ?? BLANK_CONDITION, to: '' }
      const last = current[current.length - 1]
      // A new case goes before Otherwise, which must stay last.
      return last && last.condition === null ? [...current.slice(0, -1), added, last] : [...current, added]
    })
  const removeCase = (j: number) => setCases(current => current.filter((_, k) => k !== j))

  const hint =
    next.kind === 'end'
      ? 'The run ends after this step. Every step after it is skipped.'
      : next.kind === 'step'
        ? below.length === 0
          ? 'Nothing comes after this step, so it can only end the run.'
          : 'The run goes straight to this step, whatever this step answers.'
        : 'The first case that holds wins, so the order matters. Otherwise covers every other answer.'
  // A step that decides cannot also have a `when`: the server refuses both on one step.
  const noDecide = below.length === 0 || hasCondition

  return (
    <div data-testid={`step-${n}-then`}>
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-xs text-gray-400">Then</span>
        <select
          aria-label={`What happens after step ${n}`}
          value={next.kind}
          onChange={e => setMode(e.target.value as BuilderNext['kind'])}
          className={selectClass(!!errors.next, 'w-auto')}
        >
          <option value="step" disabled={below.length === 0 && next.kind !== 'step'}>Go to a step</option>
          <option value="end">End the run</option>
          <option value="decide" disabled={noDecide && next.kind !== 'decide'}>Decide</option>
        </select>
        {next.kind === 'step' && (
          <GoesTo
            label={`Step ${n} goes to`}
            value={next.to}
            below={below}
            invalid={!!errors.next}
            endLabel="Pick a step"
            onChange={to => onChange({ next: { kind: 'step', to } })}
          />
        )}
      </div>

      {next.kind === 'decide' && (
        <ol className="mt-1.5 space-y-1.5" aria-label={`Cases of step ${n}`}>
          {whenCases.map((c, j) => (
            <li key={j} data-testid={`step-${n}-case-${j + 1}`}>
              <div className="flex flex-wrap items-center gap-2">
                <span className="text-xs text-gray-400">{j === 0 ? 'If' : 'Else if'}</span>
                <ConditionFields
                  condition={c.condition ?? BLANK_CONDITION}
                  names={readable}
                  labels={{
                    name: `What step ${n} case ${j + 1} checks`,
                    op: `How step ${n} case ${j + 1} compares`,
                    value: `Value step ${n} case ${j + 1} compares with`,
                  }}
                  errors={{
                    field: errors[`next.${j}.field`],
                    op: errors[`next.${j}.op`],
                    value: errors[`next.${j}.value`],
                  }}
                  onChange={update => setCase(j, current => ({ ...current, condition: update(current.condition ?? BLANK_CONDITION) }))}
                />
                <span className="text-xs text-gray-400">go to</span>
                <GoesTo
                  label={`Step ${n} case ${j + 1} goes to`}
                  value={c.to}
                  below={below}
                  invalid={!!errors[`next.${j}.to`]}
                  onChange={to => setCase(j, current => ({ ...current, to }))}
                />
                <button
                  type="button"
                  onClick={() => removeCase(j)}
                  aria-label={`Remove step ${n} case ${j + 1}`}
                  className="shrink-0 p-1 text-gray-500 hover:text-red-400"
                >
                  <X size={14} aria-hidden="true" />
                </button>
              </div>
              <FieldError message={errors[`next.${j}.field`]} />
              <FieldError message={errors[`next.${j}.op`]} />
              <FieldError message={errors[`next.${j}.value`]} />
              <FieldError message={errors[`next.${j}.to`]} />
            </li>
          ))}
          {otherwise && (
            <li data-testid={`step-${n}-otherwise`}>
              <div className="flex flex-wrap items-center gap-2">
                <span className="text-xs text-gray-400">Otherwise go to</span>
                <GoesTo
                  label={`Step ${n} otherwise goes to`}
                  value={otherwise.to}
                  below={below}
                  invalid={!!errors[`next.${cases.length - 1}.to`]}
                  onChange={to => setCase(cases.length - 1, current => ({ ...current, to }))}
                />
                <button
                  type="button"
                  onClick={() => removeCase(cases.length - 1)}
                  aria-label={`Remove step ${n} otherwise`}
                  className="shrink-0 p-1 text-gray-500 hover:text-red-400"
                >
                  <X size={14} aria-hidden="true" />
                </button>
              </div>
              <FieldError message={errors[`next.${cases.length - 1}.to`]} />
            </li>
          )}
          <li className="flex flex-wrap items-center gap-3">
            <button
              type="button"
              onClick={addCase}
              className="inline-flex items-center gap-1 text-xs text-gray-400 hover:text-gray-200"
            >
              <Plus size={13} aria-hidden="true" /> Add case
            </button>
            {!otherwise && (
              <button
                type="button"
                onClick={() => setCases(current => [...current, { condition: null, to: '' }])}
                className="inline-flex items-center gap-1 text-xs text-gray-400 hover:text-gray-200"
              >
                <Plus size={13} aria-hidden="true" /> Add Otherwise
              </button>
            )}
          </li>
        </ol>
      )}

      <p className="mt-1 text-[11px] text-gray-500" data-testid={`step-${n}-then-hint`}>{hint}</p>
      <FieldError message={errors.next} />
    </div>
  )
}

/**
 * "Answer format": the names this step returns, each with a type and optional
 * allowed values, written as the step's output_schema. Every name is required, so a
 * later step can always read it.
 */
function AnswerFormat({ n, stepId, answer, errors, onChange }: {
  n: number
  stepId: string
  answer: AnswerField[]
  errors: BuilderErrors
  onChange: (patch: StepPatch) => void
}) {
  const setField = (j: number, patch: (field: AnswerField) => Partial<AnswerField>) =>
    onChange(s => ({ answer: s.answer.map((f, k) => (k === j ? { ...f, ...patch(f) } : f)) }))
  const add = () => onChange(s => ({ answer: [...s.answer, { name: '', type: 'string', allowed: '' }] }))
  const remove = (j: number) => onChange(s => ({ answer: s.answer.filter((_, k) => k !== j) }))

  return (
    <fieldset className="space-y-1.5" data-testid={`step-${n}-answer`}>
      <legend className="text-xs text-gray-400">
        Answer format <span className="text-gray-600">optional</span>
      </legend>
      <p className="text-[11px] text-gray-500">
        The names this step returns, and what each holds. CAO asks the agent to return them. A later step can run
        only when one of them matches, and its prompt can use one as{' '}
        <code className="font-mono text-gray-400">{`{{steps.${stepId || 'ID'}.output.NAME}}`}</code>.
      </p>
      {answer.map((field, j) => {
        const nameError = errors[`answer.${j}.name`]
        const allowedError = errors[`answer.${j}.allowed`]
        return (
          <div key={j}>
            <div className="flex items-center gap-2">
              <input
                aria-label={`Step ${n} answer field ${j + 1} name`}
                aria-invalid={!!nameError}
                value={field.name}
                onChange={e => setField(j, () => ({ name: e.target.value }))}
                placeholder="name"
                spellCheck={false}
                className={`font-mono ${fieldClass(!!nameError, 'w-40 shrink-0')}`}
              />
              <select
                aria-label={`Step ${n} answer field ${j + 1} type`}
                value={field.type}
                onChange={e => {
                  const type = e.target.value as AnswerType
                  setField(j, f => ({ type, allowed: type === 'boolean' ? '' : f.allowed }))
                }}
                className={selectClass(false, 'w-36 shrink-0')}
              >
                {ANSWER_TYPES.map(t => <option key={t} value={t}>{ANSWER_TYPE_LABELS[t]}</option>)}
              </select>
              <input
                aria-label={`Step ${n} answer field ${j + 1} allowed values`}
                aria-invalid={!!allowedError}
                value={field.allowed}
                disabled={field.type === 'boolean'}
                onChange={e => setField(j, () => ({ allowed: e.target.value }))}
                placeholder={field.type === 'boolean' ? 'true or false' : 'allowed values, separated by commas (optional)'}
                spellCheck={false}
                className={`disabled:opacity-60 ${fieldClass(!!allowedError, 'min-w-0 flex-1')}`}
              />
              <button
                type="button"
                onClick={() => remove(j)}
                aria-label={`Remove step ${n} answer field ${j + 1}`}
                className="shrink-0 p-1 text-gray-500 hover:text-red-400"
              >
                <X size={14} aria-hidden="true" />
              </button>
            </div>
            <FieldError message={nameError} />
            <FieldError message={allowedError} />
          </div>
        )
      })}
      <FieldError message={errors.answer} />
      <div className="flex flex-wrap items-center justify-between gap-2">
        <button
          type="button"
          onClick={add}
          disabled={answer.length >= MAX_ANSWER_FIELDS}
          className="inline-flex items-center gap-1 text-xs text-gray-400 hover:text-gray-200 disabled:opacity-50"
        >
          <Plus size={13} aria-hidden="true" /> Add field
        </button>
        {answer.length > 0 && (
          <span className="text-[11px] text-gray-500" data-testid={`step-${n}-answer-example`}>
            The agent returns, for example: <code className="font-mono text-gray-300">{exampleAnswer(answer)}</code>
          </span>
        )}
      </div>
    </fieldset>
  )
}

export function StepEditor({ step, index, errors = {}, providers, earlier = [], readable, below = [], onChange }: StepEditorProps) {
  const n = index + 1
  const showNotice = useStore(s => s.showWorkflowNotice)
  const uid = useId()

  // Profile search. The generation is advanced on every query change, so a
  // response for an older query never lands under a newer one.
  const [query, setQuery] = useState('')
  const [results, setResults] = useState<ProfileSearchResult[] | null>(null)
  const [searching, setSearching] = useState(false)
  const [searchError, setSearchError] = useState<string | null>(null)
  const searchGen = useGeneration()
  useEffect(() => {
    const token = searchGen.begin()
    const q = query.trim()
    if (q === '') {
      setResults(null)
      setSearching(false)
      setSearchError(null)
      return
    }
    setSearching(true)
    const timer = setTimeout(() => {
      api.searchProfiles(q, PROFILE_SEARCH_LIMIT)
        .then(rows => {
          if (!token.isCurrent()) return
          setResults(rows)
          setSearchError(null)
        })
        .catch((e: ApiError) => {
          if (token.isCurrent()) setSearchError(e?.detail || e?.message || 'Search failed')
        })
        .finally(() => {
          if (token.isCurrent()) setSearching(false)
        })
    }, PROFILE_SEARCH_DEBOUNCE_MS)
    return () => clearTimeout(timer)
  }, [query])

  // Selecting a profile sets the agent at once, then reads the profile for its
  // provider and the params it declares. Picking a profile fills each declared
  // default, in create and edit mode alike. Only the newest selection may apply
  // either. A provider the user picks while the read is in flight wins over
  // the profile's, but the params still arrive.
  const [lookup, setLookup] = useState<Lookup>('idle')
  const [readingParams, setReadingParams] = useState(false)
  const profileGen = useGeneration()
  const providerGen = useGeneration()
  useEffect(() => () => {
    searchGen.invalidate()
    profileGen.invalidate()
    providerGen.invalidate()
  }, [])
  const selectProfile = (name: string) => {
    onChange({ agent: name })
    setQuery('')
    const token = profileGen.begin()
    const providerToken = providerGen.begin()
    setLookup('loading')
    setReadingParams(true)
    api.getProfile(name)
      .then(profile => {
        if (!token.isCurrent()) return
        const params = readDeclaredParams(profile?.params)
        onChange(s => applyDeclaredParams(s, params, true))
        if (!providerToken.isCurrent()) return
        if (profile?.provider) {
          onChange({ provider: profile.provider })
          setLookup('from-profile')
        } else {
          setLookup('no-provider')
        }
      })
      .catch(() => {
        if (!token.isCurrent()) return
        onChange(dropDeclaredParams)
        if (providerToken.isCurrent()) setLookup('error')
      })
      .finally(() => {
        if (token.isCurrent()) setReadingParams(false)
      })
  }

  // Clone copies the profile under a new name (ProfileEditorModal, clone
  // mode), then selects the copy.
  const [cloneSource, setCloneSource] = useState<string | null>(null)

  const pickProvider = (provider: string) => {
    providerGen.invalidate()
    setLookup('idle')
    onChange({ provider })
  }

  const providerOptions = providers.some(p => p.name === step.provider) || step.provider === ''
    ? providers
    : [...providers, { name: step.provider, binary: '', installed: true }]

  const setParam = (j: number, patch: Partial<BuilderParam>) =>
    onChange({ params: step.params.map((p, k) => (k === j ? { ...p, ...patch } : p)) })
  const addParam = () => onChange({ params: [...step.params, { key: '', value: '' }] })
  const removeParam = (j: number) => onChange({ params: step.params.filter((_, k) => k !== j) })

  // The params the profile declares: required ones first, each group in declaration order.
  const declared = step.declared
  const declaredRows = declared.status === 'ready'
    ? [
        ...declared.params.map((param, k) => ({ param, k })).filter(r => r.param.required),
        ...declared.params.map((param, k) => ({ param, k })).filter(r => !r.param.required),
      ]
    : []
  const setDeclaredValue = (name: string, value: string) =>
    onChange(s => {
      if (s.declared.status !== 'ready') return {}
      const k = s.declared.params.findIndex(p => p.name === name)
      if (k < 0) return {}
      return { declared: { ...s.declared, values: s.declared.values.map((v, i) => (i === k ? value : v)) } }
    })
  const reading = readingParams || declared.status === 'loading'
  const showDeclared = step.agent !== '' && (reading || declared.status !== 'unknown')

  const [advancedOpen, setAdvancedOpen] = useState(step.retries !== '' || step.onFailure !== '')
  const showAdvanced = advancedOpen || !!errors.retries

  return (
    <div className="space-y-3">
      <label className="block">
        <span className="text-xs text-gray-400">Step id</span>
        <input
          aria-label={`Step ${n} id`}
          aria-invalid={!!errors.id}
          value={step.id}
          onChange={e => onChange({ id: e.target.value })}
          spellCheck={false}
          className={`mt-1 font-mono ${fieldClass(!!errors.id)}`}
        />
      </label>
      <FieldError message={errors.id} />

      {(index > 0 || step.condition) && (
        <RunThisStep n={n} condition={step.condition} earlier={earlier} errors={errors} onChange={onChange} />
      )}

      <div>
        <span className="text-xs text-gray-400">Agent profile</span>
        {step.agent ? (
          <div className="mt-1 flex items-center gap-2">
            <span className="truncate rounded-sm bg-gray-800 px-2 py-0.5 font-mono text-sm text-gray-100" data-testid={`step-${n}-agent`}>
              {step.agent}
            </span>
            <button
              type="button"
              onClick={() => setCloneSource(step.agent)}
              aria-label={`Clone profile ${step.agent}`}
              className="inline-flex items-center gap-1 rounded-lg border border-gray-700 px-2 py-0.5 text-xs text-gray-300 hover:bg-gray-800"
            >
              <Copy size={12} aria-hidden="true" /> Clone
            </button>
            {lookup === 'loading' && <Loader2 size={12} className="animate-spin text-gray-500" aria-label="Reading the profile" />}
          </div>
        ) : (
          <p className="mt-1 text-xs text-gray-500">No profile picked yet. Search for one below.</p>
        )}
        <div className="relative mt-1.5">
          <Search size={13} aria-hidden="true" className="pointer-events-none absolute left-2 top-1/2 -translate-y-1/2 text-gray-500" />
          <input
            type="search"
            aria-label={`Search profiles for step ${n}`}
            value={query}
            onChange={e => setQuery(e.target.value)}
            placeholder="Search profiles by name, role or capability"
            className={`pl-7 ${fieldClass(!!errors.agent && !step.agent)}`}
          />
        </div>
        {searching && <p className="mt-1 text-xs text-gray-500">Searching...</p>}
        {searchError && <p className="mt-1 text-xs text-red-400" role="alert">{searchError}</p>}
        {results && !searching && (results.length === 0 ? (
          <p className="mt-1 text-xs text-gray-500">No profiles match.</p>
        ) : (
          <ul aria-label={`Profile results for step ${n}`} className="mt-1 max-h-48 overflow-y-auto rounded-lg border border-gray-700 divide-y divide-gray-800">
            {results.map(r => (
              <li key={r.name}>
                <button
                  type="button"
                  onClick={() => selectProfile(r.name)}
                  aria-label={`Use profile ${r.name}`}
                  className="block w-full px-2 py-1.5 text-left hover:bg-gray-800"
                >
                  <span className="font-mono text-sm text-gray-100">{r.name}</span>
                  <span className="ml-2 text-[11px] text-gray-500">{r.source}</span>
                  {r.description && <span className="block truncate text-xs text-gray-400">{r.description}</span>}
                </button>
              </li>
            ))}
          </ul>
        ))}
        <FieldError message={errors.agent} />
      </div>

      <div>
        <label className="block">
          <span className="text-xs text-gray-400">Provider</span>
          {providerOptions.length > 0 ? (
            <select
              aria-label={`Provider for step ${n}`}
              aria-invalid={!!errors.provider}
              value={step.provider}
              onChange={e => pickProvider(e.target.value)}
              className={`mt-1 ${selectClass(!!errors.provider)}`}
            >
              <option value="">Pick a provider</option>
              {providerOptions.map(p => (
                <option key={p.name} value={p.name}>{p.installed ? p.name : `${p.name} (not installed)`}</option>
              ))}
            </select>
          ) : (
            <input
              aria-label={`Provider for step ${n}`}
              aria-invalid={!!errors.provider}
              value={step.provider}
              onChange={e => pickProvider(e.target.value)}
              placeholder="for example claude_code"
              spellCheck={false}
              className={`mt-1 font-mono ${fieldClass(!!errors.provider)}`}
            />
          )}
        </label>
        {LOOKUP_HINTS[lookup] && <p className="mt-0.5 text-xs text-gray-500">{LOOKUP_HINTS[lookup]}</p>}
        <FieldError message={errors.provider} />
      </div>

      <div>
        <label className="block">
          <span className="text-xs text-gray-400">Call type</span>
          <select
            aria-label={`Call type for step ${n}`}
            value={step.call}
            onChange={e => onChange({ call: e.target.value as StepCall })}
            className={`mt-1 ${selectClass(false)}`}
          >
            {STEP_CALLS.map(c => <option key={c} value={c}>{CALL_LABELS[c]}</option>)}
          </select>
        </label>
        <p className="mt-0.5 text-xs text-gray-500">{CALL_HINTS[step.call]}</p>
        {isReservedCall(step.call) && (
          <p className="mt-0.5 text-xs text-amber-300" data-testid={`step-${n}-reserved`}>
            Not built yet. The step saves, validates and shows in the flow, but a run is refused until {step.call} is built.
          </p>
        )}
      </div>

      <fieldset>
        <legend className="text-xs text-gray-400">Params</legend>
        <p className="text-[11px] text-gray-500">
          Added to the end of the prompt. The profile's params come first, then the rows below in their order.
          Params are journaled in plaintext, so do not enter secrets.
        </p>
        {showDeclared && (
          <div
            role="group"
            aria-label={`Params from the profile for step ${n}`}
            className="mt-1.5 space-y-1.5 rounded-lg border border-gray-800 p-2"
          >
            <p className="text-xs text-gray-300">Params from the profile</p>
            {reading && <p className="text-[11px] text-gray-500">Reading the profile's params...</p>}
            {!reading && declared.status === 'error' && (
              <p className="text-[11px] text-amber-300">Couldn't load this profile, so its params can't be checked.</p>
            )}
            {!reading && declared.status === 'ready' && declared.params.length === 0 && (
              <p className="text-[11px] text-gray-500">
                This profile declares no params. Clone it above, or edit it in the Profiles tab, to add some.
              </p>
            )}
            {declared.status === 'ready' && declaredRows.length > 0 && (
              <div className={DECLARED_GRID}>
                {declaredRows.map(({ param, k }) => (
                  <DeclaredParamRow
                    key={param.name}
                    param={param}
                    value={declared.values[k] ?? ''}
                    error={errors[`declared.${k}`]}
                    label={`Step ${n} param ${param.name}`}
                    descriptionId={`${uid}-declared-${k}`}
                    onChange={value => setDeclaredValue(param.name, value)}
                  />
                ))}
              </div>
            )}
          </div>
        )}
        <div className="mt-1.5 space-y-1.5">
          {step.params.map((p, j) => {
            const keyError = errors[`params.${j}.key`]
            const valueError = errors[`params.${j}.value`]
            const warning = paramSpaceWarning(p.value)
            const warningId = `${uid}-param-${j}-space`
            return (
              <div key={j}>
                <div className="flex items-center gap-1.5">
                  <input
                    aria-label={`Step ${n} param ${j + 1} name`}
                    aria-invalid={!!keyError}
                    value={p.key}
                    onChange={e => setParam(j, { key: e.target.value })}
                    placeholder="name"
                    spellCheck={false}
                    className={`font-mono ${fieldClass(!!keyError, 'w-40 shrink-0')}`}
                  />
                  <input
                    aria-label={`Step ${n} param ${j + 1} value`}
                    aria-invalid={!!valueError}
                    aria-describedby={warning ? warningId : undefined}
                    value={p.value}
                    onChange={e => setParam(j, { value: e.target.value })}
                    placeholder="value"
                    spellCheck={false}
                    className={fieldClass(!!valueError, 'min-w-0 flex-1')}
                  />
                  <button
                    type="button"
                    onClick={() => removeParam(j)}
                    aria-label={`Remove step ${n} param ${j + 1}`}
                    className="shrink-0 p-1 text-gray-500 hover:text-red-400"
                  >
                    <X size={14} aria-hidden="true" />
                  </button>
                </div>
                <FieldError message={keyError} />
                <SpaceWarning id={warningId} message={warning} />
                <FieldError message={valueError} />
              </div>
            )
          })}
          <FieldError message={errors.params} />
          <button
            type="button"
            onClick={addParam}
            disabled={writtenParams(step).length >= MAX_PARAMS}
            className="inline-flex items-center gap-1 text-xs text-gray-400 hover:text-gray-200 disabled:opacity-50"
          >
            <Plus size={13} aria-hidden="true" /> Add param
          </button>
        </div>
      </fieldset>

      <label className="block">
        <span className="text-xs text-gray-400">Prompt</span>
        <textarea
          aria-label={`Prompt for step ${n}`}
          aria-invalid={!!errors.prompt}
          rows={4}
          value={step.prompt}
          onChange={e => onChange({ prompt: e.target.value })}
          placeholder="What the agent should do. Use {{workflow.inputs.NAME}} to insert an input."
          className={`mt-1 ${fieldClass(!!errors.prompt)}`}
        />
      </label>
      <FieldError message={errors.prompt} />

      <AnswerFormat n={n} stepId={step.id} answer={step.answer} errors={errors} onChange={onChange} />

      {/* Where the run goes next. It comes after the answer format, because a
          decision reads the names that format declares. */}
      <ThenThisStep
        n={n}
        next={step.next}
        below={below}
        readable={readable ?? [...earlier, ...step.answer.filter(f => f.name !== '').map(field => ({ stepId: step.id, field }))]}
        hasCondition={step.condition !== null}
        errors={errors}
        onChange={onChange}
      />

      <div>
        <button
          type="button"
          onClick={() => setAdvancedOpen(o => !o)}
          aria-expanded={showAdvanced}
          className="inline-flex items-center gap-1 text-xs text-gray-400 hover:text-gray-200"
        >
          {showAdvanced ? <ChevronDown size={13} aria-hidden="true" /> : <ChevronRight size={13} aria-hidden="true" />}
          Advanced
        </button>
        {showAdvanced && (
          <div className="mt-1.5 grid grid-cols-2 gap-2">
            <label className="block">
              <span className="text-xs text-gray-400">Retries</span>
              <input
                aria-label={`Retries for step ${n}`}
                aria-invalid={!!errors.retries}
                inputMode="numeric"
                value={step.retries}
                onChange={e => onChange({ retries: e.target.value })}
                placeholder="engine default"
                className={`mt-1 ${fieldClass(!!errors.retries)}`}
              />
              <FieldError message={errors.retries} />
            </label>
            <label className="block">
              <span className="text-xs text-gray-400">On failure</span>
              <select
                aria-label={`On failure for step ${n}`}
                value={step.onFailure}
                onChange={e => onChange({ onFailure: e.target.value as OnFailure })}
                className={`mt-1 ${selectClass(false)}`}
              >
                <option value="">engine default</option>
                <option value="halt">halt</option>
                <option value="continue">continue</option>
              </select>
            </label>
          </div>
        )}
      </div>

      {cloneSource && (
        <ProfileEditorModal
          open
          mode="clone"
          name={cloneSource}
          onClose={() => setCloneSource(null)}
          onSaved={(name, warnings) => {
            showNotice({
              type: 'success',
              message: warnings.length
                ? `Cloned to ${name}, with ${warnings.length} warning${warnings.length > 1 ? 's' : ''}`
                : `Cloned to ${name}`,
            })
            selectProfile(name)
          }}
        />
      )}
    </div>
  )
}
