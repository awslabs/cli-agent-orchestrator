import { describe, expect, it } from 'vitest'
import { layoutTeam, NODE_HEIGHT, NODE_WIDTH, primitiveLabel } from '../components/team/teamLayout'
import { launch, team } from './team-fixtures'

const at = (layout: ReturnType<typeof layoutTeam>, id: string) => {
  const placed = layout.nodes.find(p => p.node.id === id)
  if (!placed) throw new Error(`${id} not placed`)
  return { x: placed.x, y: placed.y }
}

describe('layoutTeam', () => {
  it('puts the parents above this agent and its team below, siblings in launch order', () => {
    const layout = layoutTeam(team())
    const [sup, dev, rev, tst, doc] = ['launch:1', 'launch:2', 'launch:3', 'launch:4', 'launch:5'].map(id => at(layout, id))
    expect(sup.x).toBe(dev.x)
    expect(sup.y).toBeLessThan(dev.y)
    expect(rev.y).toBe(tst.y)
    expect(rev.y).toBeGreaterThan(dev.y)
    expect(rev.x).toBeLessThan(tst.x)
    expect(doc.x).toBe(rev.x)
    expect(doc.y).toBeGreaterThan(rev.y)
    // A parent sits over the middle of its children.
    expect(dev.x).toBe((rev.x + tst.x) / 2)
  })

  it('marks only the asked-about agent as current', () => {
    const layout = layoutTeam(team())
    expect(layout.nodes.filter(p => p.current).map(p => p.node.id)).toEqual(['launch:2'])
  })

  it('labels each edge with how the child was started', () => {
    const edges = layoutTeam(team()).edges.map(e => `${e.from}>${e.to}:${e.label}`).sort()
    expect(edges).toEqual([
      'launch:1>launch:2:handoff',
      'launch:2>launch:3:assign',
      'launch:2>launch:4:assign',
      'launch:3>launch:5:handoff',
    ])
  })

  it('joins an edge from the bottom of the parent to the top of the child', () => {
    const layout = layoutTeam(team())
    const edge = layout.edges.find(e => e.to === 'launch:3')!
    const parent = at(layout, 'launch:2')
    const child = at(layout, 'launch:3')
    expect([edge.x1, edge.y1]).toEqual([parent.x + NODE_WIDTH / 2, parent.y + NODE_HEIGHT])
    expect([edge.x2, edge.y2]).toEqual([child.x + NODE_WIDTH / 2, child.y])
  })

  it('sizes the drawing to hold every node', () => {
    const layout = layoutTeam(team())
    for (const placed of layout.nodes) {
      expect(placed.x + NODE_WIDTH).toBeLessThan(layout.width)
      expect(placed.y + NODE_HEIGHT).toBeLessThan(layout.height)
    }
  })

  it('gives the same positions for the same response', () => {
    expect(layoutTeam(team())).toEqual(layoutTeam(team()))
  })

  it('draws a step under its run and an unknown parent above its child', () => {
    const run = layoutTeam({
      root: 'launch:7', truncated: false,
      nodes: [
        launch({ id: 'run:r1', kind: 'run', level: -1, launch_id: null, run_id: 'r1', primitive: null, alive: null }),
        launch({ id: 'launch:7', parent_id: 'run:r1', terminal_id: 'stp00001', primitive: 'workflow_step', parent_source: 'workflow_run' }),
      ],
    })
    expect(run.edges.map(e => e.label)).toEqual(['step'])
    expect(at(run, 'run:r1').y).toBeLessThan(at(run, 'launch:7').y)

    const unknown = layoutTeam({
      root: 'launch:8', truncated: false,
      nodes: [
        launch({ id: 'unresolved:terminal:abc12345', kind: 'unresolved', level: -1, launch_id: null, terminal_id: 'abc12345', primitive: null, alive: null, reason: 'unknown' }),
        launch({ id: 'launch:8', parent_id: 'unresolved:terminal:abc12345', terminal_id: 'kid00001' }),
      ],
    })
    expect(unknown.nodes).toHaveLength(2)
    expect(unknown.edges).toHaveLength(1)
  })

  it('places every node even when bad rows form a cycle', () => {
    const layout = layoutTeam({
      root: 'launch:1', truncated: false,
      nodes: [
        launch({ id: 'launch:1', parent_id: 'launch:2' }),
        launch({ id: 'launch:2', parent_id: 'launch:1', level: -1 }),
      ],
    })
    expect(layout.nodes.map(p => p.node.id).sort()).toEqual(['launch:1', 'launch:2'])
  })
})

describe('primitiveLabel', () => {
  it.each([
    ['operator_launch', 'operator'], ['operator_add', 'added'], ['handoff', 'handoff'], ['assign', 'assign'],
    ['workflow_step', 'step'], ['scheduled_flow', 'flow'], ['sidecar', 'sidecar'],
    ['remote_handoff', 'remote handoff'], ['remote_assign', 'remote assign'], ['unknown', 'unknown'],
  ])('names %s as "%s"', (primitive, label) => {
    expect(primitiveLabel(primitive)).toBe(label)
  })

  it('reads a primitive it does not know, and none at all', () => {
    expect(primitiveLabel('new_kind')).toBe('new kind')
    expect(primitiveLabel(null)).toBe('')
  })
})
