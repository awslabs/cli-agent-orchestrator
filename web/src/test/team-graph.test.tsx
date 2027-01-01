import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { DEFAULT_DEPTH, MAX_DEPTH, TeamGraph, teamSize, type LineageState } from '../components/team/TeamGraph'
import { launch, team } from './team-fixtures'

function state(over: Partial<LineageState> = {}): LineageState {
  return { lineage: team(), missing: false, stale: false, depth: DEFAULT_DEPTH, showMore: () => {}, ...over }
}

afterEach(cleanup)

describe('TeamGraph', () => {
  it('lets a live agent be opened, and says which agent this is', () => {
    render(<TeamGraph state={state()} onOpenAgent={() => {}} />)
    expect(screen.getByRole('group', { name: 'Team graph' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Open supervisor, live, started by operator' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Open reviewer, live, started by assign' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Open docs-writer, live, started by handoff' })).toBeInTheDocument()
    expect(screen.getByRole('img', { name: 'developer, this agent, started by handoff' })).toBeInTheDocument()
  })

  it('opens a live agent by click and by Enter', () => {
    const open = vi.fn()
    render(<TeamGraph state={state()} onOpenAgent={open} />)
    fireEvent.click(screen.getByRole('button', { name: /^Open reviewer/ }))
    fireEvent.keyDown(screen.getByRole('button', { name: /^Open docs-writer/ }), { key: 'Enter' })
    expect(open.mock.calls).toEqual([['rev00001'], ['doc00001']])
  })

  it('does not open an ended agent, whose terminal id may belong to a newer one, and says it ended', () => {
    const open = vi.fn()
    render(<TeamGraph state={state()} onOpenAgent={open} />)
    const ended = screen.getByRole('img', { name: 'tester, ended, started by assign' })
    fireEvent.click(ended)
    expect(open).not.toHaveBeenCalled()
    expect(screen.queryByRole('button', { name: /tester/ })).toBeNull()
    expect(ended).toHaveTextContent('ended')
  })

  it('marks the agents that open with a chevron, and points every edge at the child', () => {
    const { container } = render(<TeamGraph state={state()} onOpenAgent={() => {}} />)
    for (const name of [/^Open supervisor/, /^Open reviewer/, /^Open docs-writer/]) {
      expect(screen.getByRole('button', { name })).toHaveTextContent('›')
    }
    expect(screen.getByRole('img', { name: /^developer/ })).not.toHaveTextContent('›')
    const lines = container.querySelectorAll('line')
    expect(lines).toHaveLength(4)
    for (const line of lines) expect(line.getAttribute('marker-end')).toBe('url(#team-arrow)')
  })

  it('labels the edges with how each agent was started', () => {
    render(<TeamGraph state={state()} onOpenAgent={() => {}} />)
    expect(screen.getAllByText('assign')).toHaveLength(2)
    expect(screen.getAllByText('handoff')).toHaveLength(2)
  })

  it('offers more levels when the depth cut the walk, then says what is still left out', () => {
    const showMore = vi.fn()
    const { rerender } = render(<TeamGraph state={state({ lineage: team({ truncated: true }), showMore })} />)
    fireEvent.click(screen.getByRole('button', { name: 'Show more levels' }))
    expect(showMore).toHaveBeenCalledOnce()
    rerender(<TeamGraph state={state({ lineage: team({ truncated: true }), depth: MAX_DEPTH })} />)
    expect(screen.queryByRole('button', { name: 'Show more levels' })).toBeNull()
    expect(screen.getByText('Some agents are not shown.')).toBeInTheDocument()
  })

  it('says so when no team is recorded, while loading, and after a failed read', () => {
    const { rerender } = render(<TeamGraph state={state({ lineage: null, missing: true })} />)
    expect(screen.getByText('No team is recorded for this agent.')).toBeInTheDocument()
    rerender(<TeamGraph state={state({ lineage: null })} />)
    expect(screen.getByText('Loading the team…')).toBeInTheDocument()
    rerender(<TeamGraph state={state({ lineage: null, stale: true })} />)
    expect(screen.getByText("Couldn't load the team. Retrying…")).toBeInTheDocument()
  })

  it('says a refresh failed while it keeps the last graph, and says nothing when the read is fresh', () => {
    const { rerender } = render(<TeamGraph state={state({ stale: true })} onOpenAgent={() => {}} />)
    expect(screen.getByRole('status')).toHaveTextContent("Couldn't refresh the team. Retrying…")
    expect(screen.getByRole('group', { name: 'Team graph' })).toBeInTheDocument()
    rerender(<TeamGraph state={state()} onOpenAgent={() => {}} />)
    expect(screen.queryByRole('status')).toBeNull()
  })

  it('draws a workflow run and an unknown parent as their own nodes', () => {
    render(<TeamGraph onOpenAgent={() => {}} state={state({
      lineage: {
        root: 'launch:9', truncated: false,
        nodes: [
          launch({ id: 'unresolved:terminal:abc12345', kind: 'unresolved', level: -2, launch_id: null, terminal_id: 'abc12345', primitive: null, alive: null, reason: 'unknown' }),
          launch({ id: 'run:r1', kind: 'run', level: -1, launch_id: null, run_id: 'r1', primitive: null, alive: null }),
          launch({ id: 'launch:9', parent_id: 'run:r1', terminal_id: 'stp00001', target_name: 'tester', primitive: 'workflow_step' }),
        ],
      },
    })} />)
    expect(screen.getByRole('img', { name: 'Workflow run r1' })).toBeInTheDocument()
    expect(screen.getByRole('img', { name: 'Unknown parent, terminal abc12345' })).toBeInTheDocument()
    expect(screen.getByText('step')).toBeInTheDocument()
  })

  it('shortens a long agent name in its box', () => {
    render(<TeamGraph onOpenAgent={() => {}} state={state({
      lineage: { root: 'launch:1', truncated: false, nodes: [launch({ id: 'launch:1', terminal_id: 'lng00001', target_name: 'a-very-long-profile-name' })] },
    })} />)
    expect(screen.getByText('a-very-long-pro…')).toBeInTheDocument()
  })
})

describe('teamSize', () => {
  it('counts the agents, not a run or an unknown parent', () => {
    expect(teamSize(team())).toBe(5)
    expect(teamSize(null)).toBe(0)
    expect(teamSize({
      root: 'launch:9', truncated: false,
      nodes: [launch({ id: 'run:r1', kind: 'run', level: -1 }), launch({ id: 'launch:9', parent_id: 'run:r1' })],
    })).toBe(1)
  })
})
