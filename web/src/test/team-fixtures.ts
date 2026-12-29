import type { Lineage, LineageNode } from '../api'

// Lineage responses shaped like `GET /terminals/{id}/lineage` (#1667), for the
// Team graph tests. The nodes are in the route's order: by level, then by launch.

export function launch(over: Partial<LineageNode> & { id: string }): LineageNode {
  return {
    parent_id: null, level: 0, kind: 'launch', launch_id: Number(over.id.split(':')[1]) || null,
    terminal_id: null, run_id: null, primitive: 'handoff', parent_source: 'caller', root_reason: null,
    session_name: 'cao-team', target_name: null, provider: 'claude_code', alive: true, has_edge: true,
    started_at: '2026-12-29T10:00:00+00:00', ended_at: null, end_reason: null, reason: null, ...over,
  }
}

/** A supervisor, this developer, two children (one ended) and a grandchild. */
export function team(over: Partial<Lineage> = {}): Lineage {
  return {
    root: 'launch:2',
    truncated: false,
    nodes: [
      launch({ id: 'launch:1', level: -1, terminal_id: 'sup00001', target_name: 'supervisor', primitive: 'operator_launch', parent_source: 'root', root_reason: 'operator' }),
      launch({ id: 'launch:2', parent_id: 'launch:1', terminal_id: 'dev00001', target_name: 'developer' }),
      launch({ id: 'launch:3', parent_id: 'launch:2', level: 1, terminal_id: 'rev00001', target_name: 'reviewer', primitive: 'assign' }),
      launch({ id: 'launch:4', parent_id: 'launch:2', level: 1, terminal_id: 'tst00001', target_name: 'tester', primitive: 'assign', alive: false, ended_at: '2026-12-29T10:05:00+00:00', end_reason: 'deleted' }),
      launch({ id: 'launch:5', parent_id: 'launch:3', level: 2, terminal_id: 'doc00001', target_name: 'docs-writer' }),
    ],
    ...over,
  }
}
