import type { Lineage, LineageNode } from '../../api'

// Where each node of a lineage graph (`GET /terminals/{id}/lineage`, #1667) sits.
// A top-down tree: the agents that started this one above it, the agents it
// started below, siblings left to right in launch order. The same response always
// gives the same positions, so a poll that adds nothing moves nothing.

export const NODE_WIDTH = 132
export const NODE_HEIGHT = 36
const GAP_X = 16
const GAP_Y = 44
const MARGIN = 16

export interface PlacedNode {
  node: LineageNode
  x: number
  y: number
  /** The node for the terminal the graph was asked about. */
  current: boolean
}

export interface PlacedEdge {
  from: string
  to: string
  /** How the child was started, in a word or two. */
  label: string
  /** Bottom centre of the parent and top centre of the child. */
  x1: number
  y1: number
  x2: number
  y2: number
}

export interface TeamLayout {
  nodes: PlacedNode[]
  edges: PlacedEdge[]
  width: number
  height: number
}

const PRIMITIVE_LABELS: Record<string, string> = {
  operator_launch: 'operator',
  operator_add: 'added',
  handoff: 'handoff',
  assign: 'assign',
  workflow_step: 'step',
  scheduled_flow: 'flow',
  sidecar: 'sidecar',
  remote_handoff: 'remote handoff',
  remote_assign: 'remote assign',
  unknown: 'unknown',
}

/** How a launch was started, as the label of the edge into it. */
export function primitiveLabel(primitive: string | null): string {
  if (!primitive) return ''
  return PRIMITIVE_LABELS[primitive] ?? primitive.replace(/_/g, ' ')
}

export function layoutTeam(lineage: Lineage): TeamLayout {
  const byId = new Map(lineage.nodes.map(node => [node.id, node]))
  const children = new Map<string, LineageNode[]>()
  const tops: LineageNode[] = []
  // The response is ordered by level, then by launch, so children keep launch order.
  for (const node of lineage.nodes) {
    const parent = node.parent_id ? byId.get(node.parent_id) : undefined
    if (parent && parent.id !== node.id) {
      const list = children.get(parent.id) ?? []
      list.push(node)
      children.set(parent.id, list)
    } else {
      tops.push(node)
    }
  }

  const slots = new Map<string, number>()
  const seen = new Set<string>()
  let nextSlot = 0
  const place = (node: LineageNode): number => {
    seen.add(node.id)
    const kids = (children.get(node.id) ?? []).filter(kid => !seen.has(kid.id))
    if (kids.length === 0) {
      slots.set(node.id, nextSlot)
      nextSlot += 1
      return nextSlot - 1
    }
    const centres = kids.map(place)
    const slot = (centres[0] + centres[centres.length - 1]) / 2
    slots.set(node.id, slot)
    return slot
  }
  for (const top of tops) {
    if (!seen.has(top.id)) place(top)
  }
  // Only bad rows leave a node unplaced (a parent cycle); place it rather than drop it.
  for (const node of lineage.nodes) {
    if (!seen.has(node.id)) place(node)
  }

  const placedIds = lineage.nodes.filter(node => slots.has(node.id))
  const minLevel = Math.min(0, ...placedIds.map(node => node.level))
  const maxLevel = Math.max(0, ...placedIds.map(node => node.level))
  const xOf = (id: string) => MARGIN + (slots.get(id) ?? 0) * (NODE_WIDTH + GAP_X)
  const yOf = (node: LineageNode) => MARGIN + (node.level - minLevel) * (NODE_HEIGHT + GAP_Y)

  const nodes = placedIds.map(node => ({
    node,
    x: xOf(node.id),
    y: yOf(node),
    current: node.id === lineage.root,
  }))
  const edges: PlacedEdge[] = []
  for (const [parentId, kids] of children) {
    const parent = byId.get(parentId)
    if (!parent || !slots.has(parentId)) continue
    for (const kid of kids) {
      if (!slots.has(kid.id)) continue
      edges.push({
        from: parentId,
        to: kid.id,
        label: primitiveLabel(kid.primitive),
        x1: xOf(parentId) + NODE_WIDTH / 2,
        y1: yOf(parent) + NODE_HEIGHT,
        x2: xOf(kid.id) + NODE_WIDTH / 2,
        y2: yOf(kid),
      })
    }
  }
  const columns = Math.max(nextSlot, 1)
  const rows = maxLevel - minLevel + 1
  return {
    nodes,
    edges,
    width: MARGIN * 2 + columns * NODE_WIDTH + (columns - 1) * GAP_X,
    height: MARGIN * 2 + rows * NODE_HEIGHT + (rows - 1) * GAP_Y,
  }
}
