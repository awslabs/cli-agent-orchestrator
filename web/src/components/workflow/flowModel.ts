// The workflow flow diagram's model: a YAML workflow's steps as a graph, the
// "what if" evaluation, and a left-to-right layout.
//
// The graph comes from each step's `next`, the field that says where the run goes
// after it. There is nothing to guess:
//
// - `next: <step id>` is one edge to that step.
// - `next:` written empty ends the run: one edge to an end marker.
// - `next:` as a list of cases is a decision. It draws as a diamond after the
//   step, with one labelled edge per case and an edge for the Otherwise case.
//   A case whose target is empty ends the run.
//
// A step's `when` is separate: it is a guard that decides whether the step
// itself runs. A guarded step that does not run still passes the run on through
// its `next`, as the engine does.
//
// Every `next` points down the step list, so the graph is acyclic and a node's
// column is its longest distance from the first step. Nodes that share a column
// get their own row, so no two nodes overlap and every edge runs left to right.

import type { WorkflowSpecStep, WorkflowSpecNextCase } from '../../api'
import { promptStepRefs, readCondition, type BuilderCondition, type ConditionOp } from './workflowYaml'

export { promptStepRefs }

/** A comparison a guard or a decision case makes, as the condition grammar writes it. */
export type FlowCondition = BuilderCondition

/** One case of a decision: its comparison, where it goes, and how it reads. */
export interface FlowCase {
  /** null for the Otherwise case, which always holds. */
  condition: FlowCondition | null
  /** The step the run goes to, or null when the case ends the run. */
  target: string | null
  /** "location is Failure", or "otherwise". */
  label: string
}

/** A value to try in "what if": one a case or a guard compares with, or null for "anything else". */
export interface FlowChoice {
  label: string
  value: string | null
}

/**
 * One answer "what if" lets you try: a field of one step's answer that some
 * guard or decision case reads. Keyed `<step id>.<field>`.
 */
export interface FlowVariable {
  key: string
  stepId: string
  field: string
  choices: FlowChoice[]
}

/** A decision: the step whose `next` is a list of cases, drawn as a diamond. */
export interface FlowDecision {
  kind: 'decision'
  /** Stable across renders: `d:<step id>`. */
  key: string
  /** The step that decides. */
  stepId: string
  cases: FlowCase[]
  /** The fields the cases read, in order, without repeats. */
  fields: string[]
  /** No Otherwise case: an answer no case matches ends the run. */
  open: boolean
}

export interface FlowStepNode {
  kind: 'step'
  id: string
  /** Its `when` guard, or null when it runs every time. */
  guard: FlowCondition | null
  /** "if verdict is pass", or null. */
  guardLabel: string | null
}

/** Where a path ends. One per node that can end the run, keyed `<node key>:end`. */
export interface FlowEnd {
  kind: 'end'
  key: string
  /** The step or decision the path ends after. */
  sourceKey: string
}

export type FlowNode = FlowStepNode | FlowDecision | FlowEnd

export interface FlowEdge {
  from: string
  to: string
  /** The comparison this edge draws, for a decision's case. */
  label?: string
  decisionKey?: string
  /** Which case of that decision, by index. */
  caseIndex?: number
}

export interface FlowModel {
  steps: Record<string, WorkflowSpecStep>
  /** Every step id, in file order. */
  order: string[]
  nodes: FlowNode[]
  edges: FlowEdge[]
  decisions: FlowDecision[]
  /** The answers "what if" can try. */
  variables: FlowVariable[]
  /** The step a run starts at, or null for a workflow with no steps. */
  entry: string | null
}

const OP_WORDS: Record<ConditionOp, string> = {
  '==': 'is',
  '!=': 'is not',
  '>': 'is more than',
  '>=': 'is at least',
  '<': 'is less than',
  '<=': 'is at most',
  contains: 'contains',
  '!contains': 'does not contain',
}

/** A string as a finite number, or null when it is not one. */
function asNumber(text: string): number | null {
  const n = Number(text.trim())
  return Number.isFinite(n) ? n : null
}

/** The key of a step's own node. */
const stepKey = (id: string) => id
/** The key of the diamond a deciding step draws. */
export const decisionKeyOf = (stepId: string) => `d:${stepId}`
/** The key of the end marker a node's terminating paths reach. */
export const endKeyOf = (sourceKey: string) => `${sourceKey}:end`

const fold = (text: string) => text.toUpperCase().toLowerCase()

/** A whole number as the condition grammar writes one. */
const WHOLE_NUMBER_RE = /^-?[0-9]+$/

/**
 * Whether two texts are equal for `==`: as numbers when both are whole numbers,
 * as the server reads an integer literal with `int()` (`007` is 7, `-0` is 0),
 * else as text.
 */
function sameValue(a: string, b: string): boolean {
  if (WHOLE_NUMBER_RE.test(a) && WHOLE_NUMBER_RE.test(b)) {
    // shortcut: Number() rounds above 2^53, so two huge literals that differ
    // only past that point compare equal here. No real workflow compares such
    // numbers, and the server's int() is exact.
    return Number(a) === Number(b)
  }
  return a === b
}

/** Whether a comparison holds for a tried value; null is "anything else", which equals and contains nothing. */
export function branchHolds(op: ConditionOp, value: string, tried: string | null): boolean {
  switch (op) {
    case '==': return tried !== null && sameValue(tried, value)
    case '!=': return tried === null || !sameValue(tried, value)
    case 'contains': return tried !== null && fold(tried).includes(fold(value))
    case '!contains': return tried === null || !fold(tried).includes(fold(value))
    case '>':
    case '>=':
    case '<':
    case '<=': {
      const a = tried === null ? null : asNumber(tried)
      const b = asNumber(value)
      if (a === null || b === null) return false
      return op === '>' ? a > b : op === '>=' ? a >= b : op === '<' ? a < b : a <= b
    }
  }
}

/** A comparison in plain words, for an edge label or a hover card. */
export function conditionWords(condition: FlowCondition): string {
  return `${condition.field} ${OP_WORDS[condition.op]} ${condition.value}`
}

function fieldType(source: WorkflowSpecStep | undefined, field: string): string | null {
  const props = (source?.output_schema as { properties?: Record<string, { type?: unknown }> } | null | undefined)?.properties
  const type = props?.[field]?.type
  return typeof type === 'string' ? type : null
}

/** The case list of a step's `next`, or null when it is not a decision. */
function nextCases(step: WorkflowSpecStep): WorkflowSpecNextCase[] | null {
  const raw = step.next
  return Array.isArray(raw) && raw.length > 0 ? (raw as WorkflowSpecNextCase[]) : null
}

/** A case's target: the step it goes to, or null when it ends the run. */
function caseTarget(raw: WorkflowSpecNextCase, isElse: boolean): string | null {
  const value = isElse ? raw.else : raw.to
  return typeof value === 'string' && value !== '' ? value : null
}

/** The step a plain `next` goes to, or null when it ends the run (or decides). */
function plainTarget(step: WorkflowSpecStep): string | null {
  return typeof step.next === 'string' && step.next !== '' ? step.next : null
}

function decisionOf(step: WorkflowSpecStep, raw: WorkflowSpecNextCase[]): FlowDecision {
  const cases: FlowCase[] = raw.map(entry => {
    const condition = readCondition(entry.when)
    if (!condition) return { condition: null, target: caseTarget(entry, true), label: 'otherwise' }
    return { condition, target: caseTarget(entry, false), label: conditionWords(condition) }
  })
  const fields: string[] = []
  for (const c of cases) if (c.condition && !fields.includes(c.condition.field)) fields.push(c.condition.field)
  return {
    kind: 'decision',
    key: decisionKeyOf(step.id),
    stepId: step.id,
    cases,
    fields,
    open: cases.length === 0 || cases[cases.length - 1].condition !== null,
  }
}

/** Every comparison the workflow makes: its guards, then its decision cases. */
function allConditions(steps: WorkflowSpecStep[]): FlowCondition[] {
  const out: FlowCondition[] = []
  for (const step of steps) {
    const guard = readCondition(step.when)
    if (guard) out.push(guard)
    for (const entry of nextCases(step) ?? []) {
      const condition = readCondition(entry.when)
      if (condition) out.push(condition)
    }
  }
  return out
}

/**
 * The answers "what if" offers, one per field some comparison reads. A
 * true-or-false field offers true and false; any other offers each value a
 * comparison uses, then "anything else".
 */
function variablesFor(conditions: FlowCondition[], byId: Record<string, WorkflowSpecStep>): FlowVariable[] {
  const out: FlowVariable[] = []
  for (const condition of conditions) {
    const key = `${condition.stepId}.${condition.field}`
    let variable = out.find(v => v.key === key)
    if (!variable) {
      variable = { key, stepId: condition.stepId, field: condition.field, choices: [] }
      out.push(variable)
    }
    if (!variable.choices.some(c => c.value === condition.value)) {
      variable.choices.push({ label: `"${condition.value}"`, value: condition.value })
    }
  }
  return out.map(variable => {
    const type = fieldType(byId[variable.stepId], variable.field)
    if (type === 'boolean') {
      return { ...variable, choices: [{ label: 'true', value: 'true' }, { label: 'false', value: 'false' }] }
    }
    const reads = conditions.filter(c => `${c.stepId}.${c.field}` === variable.key)
    const numeric = type === 'integer' || type === 'number' || reads.some(c => NUMERIC_OPS.has(c.op))
    const numbers = numeric ? numberChoices(reads) : null
    if (numbers) return { ...variable, choices: numbers }
    return { ...variable, choices: [...variable.choices, { label: 'anything else', value: null }] }
  })
}

const NUMERIC_OPS: ReadonlySet<ConditionOp> = new Set<ConditionOp>(['>', '>=', '<', '<='])

/**
 * The numbers "what if" offers for a number field: for each comparison, the
 * value on each side of it, so every comparison can be tried both ways. For
 * `items > 1` that is 1 and 2; for `items == 3`, 3 and 4. Smallest first, written
 * as numbers. "Anything else" is left out: it would stand for no number at all,
 * which no comparison holds for. Null when a compared value is not a number.
 */
function numberChoices(reads: FlowCondition[]): FlowChoice[] | null {
  const values = new Set<number>()
  for (const c of reads) {
    const t = asNumber(c.value)
    if (t === null) return null
    // The value itself, and the nearest one on the other side of the comparison.
    values.add(t)
    values.add(c.op === '>=' || c.op === '<' ? t - 1 : t + 1)
  }
  return [...values].sort((a, b) => a - b).map(n => ({ label: String(n), value: String(n) }))
}

/** Build a YAML workflow's flow from its steps' `next`. An empty model for a workflow with no step list. */
export function buildFlow(steps: WorkflowSpecStep[] | null | undefined): FlowModel {
  const list = Array.isArray(steps) ? steps : []
  const byId: Record<string, WorkflowSpecStep> = {}
  for (const s of list) byId[s.id] = s
  const nodes: FlowNode[] = []
  const edges: FlowEdge[] = []
  const decisions: FlowDecision[] = []
  const ends = new Set<string>()

  const endEdge = (sourceKey: string, label?: string, decisionKey?: string, caseIndex?: number) => {
    const key = endKeyOf(sourceKey)
    if (!ends.has(key)) {
      ends.add(key)
      nodes.push({ kind: 'end', key, sourceKey })
    }
    edges.push({ from: sourceKey, to: key, label, decisionKey, caseIndex })
  }

  for (const step of list) {
    const guard = readCondition(step.when)
    nodes.push({
      kind: 'step',
      id: step.id,
      guard,
      guardLabel: guard ? `if ${conditionWords(guard)}` : null,
    })
    const raw = nextCases(step)
    if (raw) {
      const decision = decisionOf(step, raw)
      nodes.push(decision)
      decisions.push(decision)
      edges.push({ from: stepKey(step.id), to: decision.key })
      decision.cases.forEach((c, i) => {
        if (c.target === null) endEdge(decision.key, c.label, decision.key, i)
        else edges.push({ from: decision.key, to: stepKey(c.target), label: c.label, decisionKey: decision.key, caseIndex: i })
      })
      // A list with no Otherwise ends the run when no case matches.
      // Its case index is one past the last case, so onPath can light it as the case taken.
      if (decision.open) endEdge(decision.key, 'no case matches', decision.key, decision.cases.length)
      continue
    }
    const target = plainTarget(step)
    if (target === null) endEdge(stepKey(step.id))
    else edges.push({ from: stepKey(step.id), to: stepKey(target) })
  }

  // An edge to a step that does not exist cannot be drawn. The server refuses
  // such a file; a half-written one still has to render.
  const known = new Set(nodes.map(n => (n.kind === 'step' ? n.id : n.key)))
  return {
    steps: byId,
    order: list.map(s => s.id),
    nodes,
    edges: edges.filter(e => known.has(e.from) && known.has(e.to)),
    decisions,
    variables: variablesFor(allConditions(list), byId),
    entry: list[0]?.id ?? null,
  }
}

export type FlowState = 'run' | 'skip' | 'fail' | 'none'

/** The value "what if" tries for a comparison: the one picked, else the first choice. */
function triedValue(model: FlowModel, condition: FlowCondition, tried: Record<string, string | null>): string | null {
  const key = `${condition.stepId}.${condition.field}`
  if (key in tried) return tried[key]
  return model.variables.find(v => v.key === key)?.choices[0]?.value ?? null
}

/**
 * What "what if" works out for the tried answers: each step's state, and the
 * steps the run reaches but skips (`passed`), which still pass it on.
 */
export interface WhatIfResult {
  states: Record<string, FlowState>
  passed: Set<string>
  /** Each decision's taken case by index, keyed by its diamond; one past the last case when none holds. */
  taken: Record<string, number>
}

/** The path key that marks a decision's case as taken (see onPath and FlowDiagram). */
export const caseKeyOf = (decisionKey: string, caseIndex: number) => `${decisionKey}#${caseIndex}`

/**
 * Which steps a run would reach for the tried answers, keyed by step id. One
 * pass in file order, as the engine drives: a step no `next` leads to is
 * skipped, a step whose guard is false or whose prompt reads a skipped step's
 * answer is skipped but still passes the run on, and a step that runs sends it
 * on through its `next`. A comparison that reads a skipped step reads as false,
 * as the engine treats a missing answer.
 */
export function whatIf(model: FlowModel, tried: Record<string, string | null>): Record<string, FlowState> {
  return whatIfPath(model, tried).states
}

/** `whatIf`, plus the steps the run reaches and skips on a false guard, for `onPath`. */
export function whatIfPath(model: FlowModel, tried: Record<string, string | null>): WhatIfResult {
  const states: Record<string, FlowState> = {}
  const passed = new Set<string>()
  const takenCases: Record<string, number> = {}
  const onPath = new Set(model.entry ? [model.entry] : [])
  const holds = (condition: FlowCondition): boolean => {
    if (states[condition.stepId] === 'skip') return false
    return branchHolds(condition.op, condition.value, triedValue(model, condition, tried))
  }
  for (const id of model.order) {
    const step = model.steps[id]
    if (!onPath.has(id)) {
      states[id] = 'skip'
      continue
    }
    const guard = readCondition(step.when)
    // A step whose prompt reads the answer of a skipped step is skipped too
    // (the engine's upstream_skipped), and passes the run on like a false guard.
    // A deciding one has no answer, so each case naming it reads as false.
    const ran = (!guard || holds(guard)) && !promptStepRefs(step.prompt).some(ref => states[ref] === 'skip')
    states[id] = ran ? 'run' : 'skip'
    if (!ran) passed.add(id)
    const raw = nextCases(step)
    if (!raw) {
      // A guarded step that is skipped still passes the run on.
      const target = plainTarget(step)
      if (target !== null) onPath.add(target)
      continue
    }
    const decision = model.decisions.find(d => d.stepId === id)
    if (!decision) continue
    const index = decision.cases.findIndex(c => c.condition === null || holds(c.condition))
    takenCases[decision.key] = index < 0 ? decision.cases.length : index
    const target = index < 0 ? null : decision.cases[index].target
    if (target) onPath.add(target)
  }
  return { states, passed, taken: takenCases }
}

/**
 * The case a finished run took at each decision, read from which steps it
 * reached. Every `next` points down the list, so whatever the run reached after
 * a decision it reached through the taken case's target. That target is the
 * first case target, in file order, that is on the path. With none on the path,
 * the run ended there: through a case with no target, or through no case at all.
 */
export function takenFromPath(model: FlowModel, on: ReadonlySet<string>): Record<string, number> {
  const position = new Map(model.order.map((id, i) => [id, i]))
  const taken: Record<string, number> = {}
  for (const d of model.decisions) {
    if (!on.has(d.stepId)) continue
    let best = -1
    d.cases.forEach((c, i) => {
      if (!c.target || !on.has(c.target)) return
      if (best < 0 || (position.get(c.target) ?? 0) < (position.get(d.cases[best].target!) ?? 0)) best = i
    })
    if (best < 0) best = d.cases.findIndex(c => c.target === null)
    taken[d.key] = best < 0 ? d.cases.length : best
  }
  return taken
}

/**
 * The `step.skipped` reasons after which the engine still passes the run on
 * through the step: its `when` did not hold, or its prompt reads the answer of
 * a skipped step. Any other skip (`not_on_path`, a halt, a cancel) is off the path.
 */
export const PASS_THROUGH_REASONS: ReadonlySet<string> = new Set(['condition_false', 'upstream_skipped'])

/** Node states from a run's step rows: completed and running are "run", skipped is "skip", failed is "fail". */
export function runStates(steps: { id: string; state: string }[]): Record<string, FlowState> {
  const states: Record<string, FlowState> = {}
  for (const s of steps) {
    states[s.id] = s.state === 'skipped' ? 'skip' : s.state === 'failed' ? 'fail' : s.state === 'pending' ? 'none' : 'run'
  }
  return states
}

/**
 * Every node key on the path for the given step states: the steps that ran (or
 * failed), the skipped steps in `passed` (reached, then skipped by a guard, so
 * the run went on through them), each deciding step's diamond, and an end marker
 * when the node before it is on the path and no node it leads to is. It also
 * holds a case key (caseKeyOf) for the case each decision took: `taken` when What
 * if knows it, else read from the path (takenFromPath). An edge is lit when both
 * its ends are on the path; an edge out of a diamond only when its case is the
 * taken one (FlowDiagram), so two cases that rejoin do not both light.
 */
export function onPath(
  model: FlowModel,
  states: Record<string, FlowState>,
  passed: ReadonlySet<string> = new Set(),
  taken?: Record<string, number>,
): Set<string> {
  const on = new Set<string>()
  for (const id of model.order) {
    if (states[id] === 'run' || states[id] === 'fail') on.add(id)
    else if (states[id] === 'skip' && passed.has(id)) on.add(id)
  }
  for (const d of model.decisions) if (on.has(d.stepId)) on.add(d.key)
  for (const node of model.nodes) {
    if (node.kind !== 'end') continue
    if (!on.has(node.sourceKey)) continue
    const went = model.edges.some(e => e.from === node.sourceKey && e.to !== node.key && on.has(e.to))
    if (!went) on.add(node.key)
  }
  const cases = taken ?? takenFromPath(model, on)
  for (const d of model.decisions) {
    if (on.has(d.key) && cases[d.key] !== undefined) on.add(caseKeyOf(d.key, cases[d.key]))
  }
  return on
}

/** Whether an edge is lit for a path from onPath: a case edge only when its case was taken. */
export function edgeLit(path: ReadonlySet<string> | null, edge: Pick<FlowEdge, 'from' | 'to' | 'decisionKey' | 'caseIndex'>): boolean {
  if (!path || !path.has(edge.from)) return false
  if (edge.decisionKey !== undefined && edge.caseIndex !== undefined) return path.has(caseKeyOf(edge.decisionKey, edge.caseIndex))
  return path.has(edge.to)
}

// ---------------------------------------------------------------------------
// Layout, left to right.
// ---------------------------------------------------------------------------

export interface FlowSizes {
  nodeW: number
  nodeH: number
  colGap: number
  rowGap: number
  diamondW: number
  diamondH: number
  pad: number
  /** Extra room after a decision, for the case labels. */
  branchGap: number
}

export const FULL_SIZES: FlowSizes = { nodeW: 210, nodeH: 78, colGap: 70, rowGap: 118, diamondW: 150, diamondH: 74, pad: 40, branchGap: 120 }
export const COMPACT_SIZES: FlowSizes = { nodeW: 190, nodeH: 36, colGap: 46, rowGap: 52, diamondW: 40, diamondH: 36, pad: 14, branchGap: 0 }

export interface PlacedNode {
  id: string
  x: number
  y: number
  w: number
  h: number
  /** Its `when` guard in plain words, or null. */
  guardLabel: string | null
}
export interface PlacedDiamond { key: string; decision: FlowDecision; x: number; y: number; w: number; h: number }
/** Where a path ends, drawn as a small "Run ends" box. */
export interface PlacedEnd { id: string; sourceKey: string; x: number; y: number; w: number; h: number }
export interface PlacedEdge {
  from: string
  to: string
  x1: number; y1: number; x2: number; y2: number
  label?: string
  /** For hot or cold drawing: the decision and case it belongs to, if any. */
  decisionKey?: string
  caseIndex?: number
}
export interface FlowLayout {
  nodes: PlacedNode[]
  diamonds: PlacedDiamond[]
  ends: PlacedEnd[]
  edges: PlacedEdge[]
  width: number
  height: number
}

/** The key a node is placed and connected under. */
function keyOf(node: FlowNode): string {
  return node.kind === 'step' ? node.id : node.key
}

const END_W = 130
const endSize = (s: FlowSizes) => ({ w: Math.min(s.nodeW, END_W), h: Math.min(s.nodeH, 36) })

function sizeOf(node: FlowNode, s: FlowSizes): { w: number; h: number } {
  if (node.kind === 'step') return { w: s.nodeW, h: s.nodeH }
  if (node.kind === 'decision') return { w: s.diamondW, h: s.diamondH }
  return endSize(s)
}

/**
 * Positions for every node, diamond, end marker and edge. A node's column is its
 * longest distance from the entry step, so every edge goes left to right; nodes
 * that share a column are stacked in their own rows, centred on the diagram.
 * Node x,y are top-left corners.
 */
export function layoutFlow(model: FlowModel, s: FlowSizes): FlowLayout {
  const out: FlowLayout = { nodes: [], diamonds: [], ends: [], edges: [], width: s.pad * 2 + s.nodeW, height: s.pad * 2 + s.nodeH }
  if (model.nodes.length === 0) return out

  // The longest distance from the entry. `model.nodes` is in file order, with a
  // step's own diamond and end marker right after it, and every edge points to
  // that step's own nodes or to a later step, so one pass relaxes every edge
  // after its source is final.
  const column: Record<string, number> = {}
  const outgoing = new Map<string, FlowEdge[]>()
  for (const edge of model.edges) {
    const list = outgoing.get(edge.from)
    if (list) list.push(edge)
    else outgoing.set(edge.from, [edge])
  }
  for (const node of model.nodes) {
    const key = keyOf(node)
    const at = column[key] ?? 0
    column[key] = at
    for (const edge of outgoing.get(key) ?? []) {
      column[edge.to] = Math.max(column[edge.to] ?? 0, at + 1)
    }
  }

  // One row per node in a column, in file order. An edge that skips a column
  // (a case that goes past the step below its decision) gets an empty lane, null,
  // in each column it crosses, in the middle of that column. The nodes there move
  // off the middle, so the edge does not run behind them and its label does not
  // sit on theirs. shortcut: one lane per column, placed for edges whose two ends
  // sit in the middle of their own columns, as a decision and the step it rejoins
  // usually do.
  const laned = new Set<number>()
  for (const edge of model.edges) {
    const from = column[edge.from]
    const to = column[edge.to]
    if (from === undefined || to === undefined) continue
    for (let c = from + 1; c < to; c++) laned.add(c)
  }
  const rows = new Map<number, (FlowNode | null)[]>()
  for (const node of model.nodes) {
    const c = column[keyOf(node)]
    const list = rows.get(c)
    if (list) list.push(node)
    else rows.set(c, [node])
  }
  for (const c of laned) {
    const list = rows.get(c)
    if (list) list.splice(Math.ceil(list.length / 2), 0, null)
  }
  const columns = [...rows.keys()].sort((a, b) => a - b)
  const maxRows = Math.max(1, ...columns.map(c => rows.get(c)!.length))
  const midY = s.pad + ((maxRows - 1) * s.rowGap) / 2
  const rowY = (i: number, n: number) => midY + (i - (n - 1) / 2) * s.rowGap

  // Column x: as wide as its widest node, plus room for case labels after a decision.
  const x: Record<number, number> = {}
  let cursor = s.pad
  for (const c of columns) {
    x[c] = cursor
    const list = rows.get(c)!.filter((node): node is FlowNode => node !== null)
    const width = Math.max(...list.map(node => sizeOf(node, s).w))
    const labelled = list.some(node => node.kind === 'decision')
    cursor += width + s.colGap + (labelled ? s.branchGap : 0)
  }

  const place: Record<string, { x: number; y: number; w: number; h: number }> = {}
  for (const c of columns) {
    const list = rows.get(c)!
    list.forEach((node, i) => {
      if (node === null) return // an empty lane
      const { w, h } = sizeOf(node, s)
      const centre = rowY(i, list.length) + s.nodeH / 2
      const spot = { x: x[c], y: centre - h / 2, w, h }
      place[keyOf(node)] = spot
      if (node.kind === 'step') out.nodes.push({ id: node.id, x: spot.x, y: spot.y, w, h, guardLabel: node.guardLabel })
      else if (node.kind === 'decision') out.diamonds.push({ key: node.key, decision: node, x: spot.x, y: spot.y, w, h })
      else out.ends.push({ id: node.key, sourceKey: node.sourceKey, x: spot.x, y: spot.y, w, h })
    })
  }

  for (const edge of model.edges) {
    const from = place[edge.from]
    const to = place[edge.to]
    if (!from || !to) continue
    out.edges.push({
      from: edge.from,
      to: edge.to,
      x1: from.x + from.w,
      y1: from.y + from.h / 2,
      x2: to.x,
      y2: to.y + to.h / 2,
      label: edge.label,
      decisionKey: edge.decisionKey,
      caseIndex: edge.caseIndex,
    })
  }

  out.width = Math.max(cursor - s.colGap + s.pad, s.pad * 2 + s.nodeW)
  out.height = midY + ((maxRows - 1) * s.rowGap) / 2 + s.nodeH + s.pad
  return out
}
