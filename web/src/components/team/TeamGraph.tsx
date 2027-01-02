import { useEffect, useMemo, useRef, useState, type KeyboardEvent } from 'react'
import { api, type ApiError, type Lineage, type LineageNode } from '../../api'
import { usePoller } from '../../hooks/usePoller'
import { layoutTeam, NODE_HEIGHT, NODE_WIDTH, primitiveLabel, type PlacedNode } from './teamLayout'

// The Team tab of the agent screen (#1667): who started this agent and whom it
// started, drawn from `GET /terminals/{id}/lineage`. Live agents open their own
// screen. An ended agent does not: its terminal id may belong to a newer agent.

export const DEFAULT_DEPTH = 10
export const MAX_DEPTH = 25
const POLL_MS = 5000
const LABEL_CHARS = 16
/** A shorter name when the box also holds "ended" or the open chevron. */
const ENDED_LABEL_CHARS = 12

export interface LineageState {
  lineage: Lineage | null
  /** The terminal has no launch record (404), so there is no team to draw. */
  missing: boolean
  /** The last refresh failed; `lineage` is the last good one. */
  stale: boolean
  depth: number
  showMore: () => void
}

/** The lineage of one agent: read once for the tab's count, then every 5 s while `polling`. */
export function useLineage(terminalId: string, polling: boolean): LineageState {
  const [lineage, setLineage] = useState<Lineage | null>(null)
  const [missing, setMissing] = useState(false)
  const [depth, setDepth] = useState(DEFAULT_DEPTH)

  const pollingRef = useRef(polling)
  pollingRef.current = polling

  const load = async () => {
    try {
      setLineage(await api.getLineage(terminalId, depth))
      setMissing(false)
    } catch (e) {
      // 404: no launch record. 422: an id the route cannot take, as the agent screen treats it.
      if ([404, 422].includes((e as ApiError).status ?? 0)) {
        setLineage(null)
        setMissing(true)
        return
      }
      throw e
    }
  }

  // Once per agent, for the tab's count. A tab that opens on Team is read by the
  // poller below, which runs at once, so that case reads only once.
  useEffect(() => {
    if (!pollingRef.current) load().catch(() => {})
  }, [terminalId])
  // No launch record is an answer, not a failure: stop asking for this agent.
  const poller = usePoller(load, POLL_MS, { enabled: polling && !missing })
  const { refresh } = poller
  useEffect(() => {
    if (depth !== DEFAULT_DEPTH) refresh()
  }, [depth, refresh])

  return { lineage, missing, stale: poller.stale, depth, showMore: () => setDepth(MAX_DEPTH) }
}

/** How many agents the lineage holds, for the tab label. */
export function teamSize(lineage: Lineage | null): number {
  return lineage ? lineage.nodes.filter(node => node.kind === 'launch').length : 0
}

function nodeName(node: LineageNode): string {
  if (node.kind === 'run') return 'Workflow run'
  if (node.kind === 'unresolved') return 'Unknown parent'
  return node.target_name || node.terminal_id || 'agent'
}

function shortLabel(text: string, chars: number): string {
  return text.length > chars ? `${text.slice(0, chars - 1)}…` : text
}

function describe(placed: PlacedNode): string {
  const { node } = placed
  const name = nodeName(node)
  if (node.kind === 'run') return `${name} ${node.run_id ?? ''}`.trim()
  if (node.kind === 'unresolved') return `${name}, terminal ${node.terminal_id ?? 'unknown'}`
  const how = primitiveLabel(node.primitive)
  const state = node.alive ? 'live' : 'ended'
  const parts = [name, placed.current ? 'this agent' : state]
  if (how) parts.push(`started by ${how}`)
  return parts.join(', ')
}

interface TeamGraphProps {
  state: LineageState
  onOpenAgent?: (terminalId: string) => void
}

export function TeamGraph({ state, onOpenAgent }: TeamGraphProps) {
  const { lineage, missing, stale, depth, showMore } = state
  const layout = useMemo(() => (lineage ? layoutTeam(lineage) : null), [lineage])
  const scroller = useRef<HTMLDivElement>(null)
  const centred = useRef(false)

  // Bring this agent into view once; later polls leave the user's scroll alone.
  useEffect(() => {
    const box = scroller.current
    const current = layout?.nodes.find(placed => placed.current)
    if (!box || !current || centred.current) return
    centred.current = true
    box.scrollLeft = Math.max(0, current.x + NODE_WIDTH / 2 - box.clientWidth / 2)
  }, [layout])

  if (missing) {
    return <p className="p-6 text-center text-base text-gray-400">No team is recorded for this agent.</p>
  }
  if (!layout) {
    return (
      <p className="p-6 text-center text-base text-gray-400">
        {stale ? "Couldn't load the team. Retrying…" : 'Loading the team…'}
      </p>
    )
  }

  const open = (placed: PlacedNode) => {
    const id = placed.node.terminal_id
    if (id && onOpenAgent) onOpenAgent(id)
  }
  const onKey = (placed: PlacedNode) => (event: KeyboardEvent<SVGGElement>) => {
    if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault()
      open(placed)
    }
  }

  return (
    <section aria-label="Team" className="flex min-h-0 flex-1 flex-col bg-[#0f0f14]">
      {stale && (
        // The graph below is the last good read, so say that it may be out of date.
        <p role="status" className="shrink-0 border-b border-gray-800 px-3 py-1.5 text-sm text-amber-300">
          Couldn't refresh the team. Retrying…
        </p>
      )}
      <div ref={scroller} className="min-h-0 flex-1 overflow-auto">
        <svg
          role="group"
          aria-label="Team graph"
          width={layout.width}
          height={layout.height}
          viewBox={`0 0 ${layout.width} ${layout.height}`}
          className="mx-auto block"
        >
          <defs>
            <marker id="team-arrow" viewBox="0 0 8 8" refX={7} refY={4} markerWidth={7} markerHeight={7} orient="auto">
              <path d="M0 0 L8 4 L0 8 z" className="fill-gray-500" />
            </marker>
          </defs>
          <g className="stroke-gray-600" strokeWidth={1.5}>
            {layout.edges.map(edge => (
              <line key={`${edge.from}>${edge.to}`} x1={edge.x1} y1={edge.y1} x2={edge.x2} y2={edge.y2 - 1}
                markerEnd="url(#team-arrow)" />
            ))}
          </g>
          {layout.edges.map(edge => {
            if (!edge.label) return null
            const x = (edge.x1 + edge.x2) / 2
            const y = (edge.y1 + edge.y2) / 2
            const width = edge.label.length * 6 + 10
            return (
              <g key={`${edge.from}>${edge.to}`} transform={`translate(${x} ${y})`}>
                <rect x={-width / 2} y={-8} width={width} height={16} rx={8} className="fill-[#0f0f14]" />
                <text textAnchor="middle" y={3.5} className="fill-gray-300 text-[10px]">{edge.label}</text>
              </g>
            )
          })}
          {layout.nodes.map(placed => {
            const { node } = placed
            const live = node.kind === 'launch' && node.alive === true
            const clickable = live && !placed.current && Boolean(node.terminal_id) && Boolean(onOpenAgent)
            const ended = node.kind === 'launch' && !live
            const dashed = ended || node.kind === 'unresolved'
            const box = placed.current
              ? 'fill-emerald-950 stroke-emerald-600'
              : dashed
                ? 'fill-[#0f0f14] stroke-gray-600'
                : node.kind === 'run'
                  ? 'fill-gray-900 stroke-sky-700'
                  : 'fill-gray-900 stroke-gray-700'
            const text = placed.current
              ? 'fill-white font-semibold'
              : dashed ? 'fill-gray-500' : 'fill-gray-200'
            return (
              <g
                key={node.id}
                transform={`translate(${placed.x} ${placed.y})`}
                role={clickable ? 'button' : 'img'}
                tabIndex={clickable ? 0 : undefined}
                aria-label={clickable ? `Open ${describe(placed)}` : describe(placed)}
                onClick={clickable ? () => open(placed) : undefined}
                onKeyDown={clickable ? onKey(placed) : undefined}
                className={clickable ? 'cursor-pointer outline-none [&:focus-visible>rect]:stroke-emerald-400' : undefined}
              >
                <rect
                  width={NODE_WIDTH}
                  height={NODE_HEIGHT}
                  rx={8}
                  className={box}
                  strokeWidth={placed.current ? 2 : 1}
                  strokeDasharray={dashed ? '4 3' : undefined}
                />
                {node.kind === 'launch' && (
                  <circle cx={15} cy={NODE_HEIGHT / 2} r={3.5} className={live ? 'fill-emerald-400' : 'fill-gray-600'} />
                )}
                <text x={node.kind === 'launch' ? 25 : 12} y={NODE_HEIGHT / 2 + 4} className={`text-[11px] ${text}`}>
                  {shortLabel(nodeName(node), ended || clickable ? ENDED_LABEL_CHARS : LABEL_CHARS)}
                </text>
                {ended && (
                  <text x={NODE_WIDTH - 10} y={NODE_HEIGHT / 2 + 4} textAnchor="end" className="fill-gray-500 text-[10px]">ended</text>
                )}
                {clickable && (
                  <text x={NODE_WIDTH - 12} y={NODE_HEIGHT / 2 + 5} textAnchor="end" aria-hidden="true" className="fill-gray-500 text-[14px]">›</text>
                )}
              </g>
            )
          })}
        </svg>
      </div>
      {lineage?.truncated && (
        <div className="shrink-0 border-t border-gray-800 px-3 py-2 text-sm text-gray-400">
          {depth < MAX_DEPTH ? (
            <button type="button" onClick={showMore}
              className="min-h-11 rounded-lg bg-gray-800 px-3 text-gray-100 active:bg-gray-700">
              Show more levels
            </button>
          ) : (
            <span>Some agents are not shown.</span>
          )}
        </div>
      )}
    </section>
  )
}
