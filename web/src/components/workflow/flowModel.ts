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
import { readCondition, type BuilderCondition, type ConditionOp } from './workflowYaml'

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

/** Whether a comparison holds for a tried value; null is "anything else", which equals and contains nothing. */
export function branchHolds(op: ConditionOp, value: string, tried: string | null): boolean {
  switch (op) {
    case '==': return tried !== null && tried === value
    case '!=': return tried === null || tried !== value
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
    if (fieldType(byId[variable.stepId], variable.field) === 'boolean') {
      return { ...variable, choices: [{ label: 'true', value: 'true' }, { label: 'false', value: 'false' }] }
    }
    return { ...variable, choices: [...variable.choices, { label: 'anything else', value: null }] }
  })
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
      if (decision.open) endEdge(decision.key, 'no case matches')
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
 * Which steps a run would reach for the tried answers, keyed by step id. One
 * pass in file order, as the engine drives: a step no `next` leads to is
 * skipped, a step whose guard is false is skipped but still passes the run on,
 * and a step that runs sends it on through its `next`. A comparison that reads a
 * skipped step reads as false, as the engine treats a missing answer.
 */
export function whatIf(model: FlowModel, tried: Record<string, string | null>): Record<string, FlowState> {
  const states: Record<string, FlowState> = {}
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
    const ran = !guard || holds(guard)
    states[id] = ran ? 'run' : 'skip'
    const raw = nextCases(step)
    if (!raw) {
      // A guarded step that is skipped still passes the run on.
      const target = plainTarget(step)
      if (target !== null) onPath.add(target)
      continue
    }
    const decision = model.decisions.find(d => d.stepId === id)
    const taken = decision?.cases.find(c => c.condition === null || holds(c.condition))
    if (taken?.target) onPath.add(taken.target)
  }
  return states
}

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
 * failed), each deciding step's diamond, and an end marker when the node before
 * it is on the path and no step it leads to ran. An edge is lit when both its
 * ends are on the path (FlowDiagram), so a decision lights only the case whose
 * target ran.
 */
export function onPath(model: FlowModel, states: Record<string, FlowState>): Set<string> {
  const on = new Set<string>()
  for (const id of model.order) if (states[id] === 'run' || states[id] === 'fail') on.add(id)
  for (const d of model.decisions) if (on.has(d.stepId)) on.add(d.key)
  for (const node of model.nodes) {
    if (node.kind !== 'end') continue
    if (!on.has(node.sourceKey)) continue
    const went = model.edges.some(e => e.from === node.sourceKey && e.to !== node.key && on.has(e.to))
    if (!went) on.add(node.key)
  }
  return on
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

  // One row per node in a column, in file order.
  const rows = new Map<number, FlowNode[]>()
  for (const node of model.nodes) {
    const c = column[keyOf(node)]
    const list = rows.get(c)
    if (list) list.push(node)
    else rows.set(c, [node])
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
    const list = rows.get(c)!
    const width = Math.max(...list.map(node => sizeOf(node, s).w))
    const labelled = list.some(node => node.kind === 'decision')
    cursor += width + s.colGap + (labelled ? s.branchGap : 0)
  }

  const place: Record<string, { x: number; y: number; w: number; h: number }> = {}
  for (const c of columns) {
    const list = rows.get(c)!
    list.forEach((node, i) => {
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
