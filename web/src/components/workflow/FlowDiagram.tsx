// FlowDiagram — draws a FlowModel left to right: a node per step, a diamond for
// each deciding step, an edge per `next` labelled with its case's comparison,
// and a "Run ends" box wherever a path ends. The same renderer serves the small
// preview (compact) and the flow modal (full); the caller positions and scales it.

import type { ReactNode } from 'react'
import {
  COMPACT_SIZES,
  FULL_SIZES,
  layoutFlow,
  type FlowLayout,
  type FlowModel,
  edgeLit,
  type FlowState,
} from './flowModel'

export interface FlowDiagramProps {
  model: FlowModel
  compact?: boolean
  /** Node states to colour by; without them every node is drawn plainly. */
  states?: Record<string, FlowState> | null
  /** Ids on the highlighted path (see onPath). */
  path?: Set<string> | null
  selected?: string | null
  /** A badge for a node in full mode, such as "would run" or "completed". */
  badge?: (id: string) => ReactNode
  onNodeClick?: (id: string) => void
  onNodeHover?: (id: string | null) => void
  /** Extra content placed in the diagram's own coordinates, such as a hover card. */
  children?: (layout: FlowLayout) => ReactNode
}

const NODE_TONE: Record<FlowState, string> = {
  run: 'border-emerald-500/70',
  fail: 'border-red-400/80',
  skip: 'border-dashed border-gray-600 opacity-45',
  none: 'border-gray-700',
}

export function flowLayout(model: FlowModel, compact = false): FlowLayout {
  return layoutFlow(model, compact ? COMPACT_SIZES : FULL_SIZES)
}

function edgePath(x1: number, y1: number, x2: number, y2: number): string {
  if (Math.abs(y1 - y2) < 1) return `M${x1},${y1} L${x2},${y2}`
  const mx = x1 + Math.min(60, (x2 - x1) / 2)
  return `M${x1},${y1} C${mx},${y1} ${mx},${y2} ${x2 - 10},${y2} L${x2},${y2}`
}

export function FlowDiagram({ model, compact = false, states = null, path = null, selected = null, badge, onNodeClick, onNodeHover, children }: FlowDiagramProps) {
  const s = compact ? COMPACT_SIZES : FULL_SIZES
  const layout = layoutFlow(model, s)
  // A case edge out of a diamond lights only when its case was taken (onPath).
  const lit = (e: { from: string; to: string; decisionKey?: string; caseIndex?: number }) => edgeLit(path, e)
  const stepNumber = (id: string) => model.order.indexOf(id) + 1

  return (
    <div className="relative" style={{ width: layout.width, height: layout.height }} data-testid={compact ? 'flow-preview-diagram' : 'flow-diagram'}>
      <svg width={layout.width} height={layout.height} className="absolute inset-0" aria-hidden="true">
        <defs>
          <marker id="flow-arrow" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto"><path d="M0,0 L8,4 L0,8 z" fill="#4b5a70" /></marker>
          <marker id="flow-arrow-hot" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto"><path d="M0,0 L8,4 L0,8 z" fill="#10b981" /></marker>
        </defs>
        {layout.edges.map((e, i) => {
          const hot = lit(e)
          const dashed = !!path && !hot
          return (
            <path
              key={i}
              d={edgePath(e.x1, e.y1, e.x2, e.y2)}
              fill="none"
              stroke={hot ? '#10b981' : '#4b5a70'}
              strokeWidth={hot ? 2.5 : compact ? 1.5 : 2}
              strokeDasharray={dashed ? '6 5' : undefined}
              markerEnd={compact ? undefined : `url(#flow-arrow${hot ? '-hot' : ''})`}
              data-testid={`flow-edge-${e.from}-${e.to}`}
              data-hot={hot ? 'true' : undefined}
            />
          )
        })}
        {layout.diamonds.map(d => {
          const cx = d.x + d.w / 2
          const cy = d.y + d.h / 2
          return (
            <polygon
              key={d.key}
              points={`${cx},${d.y} ${d.x + d.w},${cy} ${cx},${d.y + d.h} ${d.x},${cy}`}
              fill="#17140a"
              stroke="#b7791f"
              strokeWidth={1.5}
            />
          )
        })}
      </svg>

      {!compact && layout.diamonds.map(d => (
        <div
          key={d.key}
          className="pointer-events-none absolute flex flex-col items-center justify-center text-center leading-tight"
          style={{ left: d.x, top: d.y, width: d.w, height: d.h }}
          data-testid={`flow-decision-${d.decision.stepId}`}
        >
          <span className="text-[10.5px] text-gray-400">decides on</span>
          <span className="max-w-[7rem] truncate font-mono text-xs text-amber-300">{d.decision.fields.join(', ') || 'its answer'}</span>
        </div>
      ))}

      {!compact && layout.edges.filter(e => e.label).map((e, i) => (
        <span
          key={`l${i}`}
          className={`pointer-events-none absolute -translate-y-1/2 whitespace-nowrap rounded-md border px-1.5 py-0.5 font-mono text-[11px] ${
            lit(e) ? 'border-emerald-600/60 bg-gray-950 text-emerald-200' : 'border-gray-700 bg-gray-950 text-gray-300'
          }`}
          style={{ left: e.x1 + 14, top: e.y2 }}
          data-testid={`flow-edge-label-${e.from}-${e.to}`}
        >
          {e.label}
        </span>
      ))}

      {layout.ends.map(el => {
        const taken = !!path && path.has(el.id)
        return (
          <div
            key={el.id}
            data-testid={`flow-end-${el.sourceKey}`}
            data-hot={taken ? 'true' : undefined}
            title="The run ends on this path"
            className={`absolute flex items-center justify-center rounded-lg border-[1.5px] border-dashed text-center ${
              taken ? 'border-emerald-500/70 text-emerald-200' : 'border-gray-600 text-gray-400'
            } bg-[#111a27] ${compact ? 'text-[11px]' : 'text-xs'}`}
            style={{ left: el.x, top: el.y, width: el.w, height: el.h }}
          >
            Run ends
          </div>
        )
      })}

      {layout.nodes.map(n => {
        const step = model.steps[n.id]
        const state = states?.[n.id] ?? 'none'
        const tone = states ? NODE_TONE[state] : 'border-gray-700'
        const isSelected = selected === n.id
        const returns = Object.keys(((step?.output_schema as { properties?: Record<string, unknown> } | null)?.properties) ?? {})
        const interactive = !!onNodeClick
        const Tag = interactive ? 'button' : 'div'
        return (
          <Tag
            key={n.id}
            type={interactive ? 'button' : undefined}
            onClick={interactive ? () => onNodeClick!(n.id) : undefined}
            onMouseEnter={onNodeHover ? () => onNodeHover(n.id) : undefined}
            onMouseLeave={onNodeHover ? () => onNodeHover(null) : undefined}
            onFocus={onNodeHover ? () => onNodeHover(n.id) : undefined}
            aria-label={interactive ? `Step ${stepNumber(n.id)}: ${n.id}` : undefined}
            aria-pressed={interactive ? isSelected : undefined}
            data-testid={`flow-node-${n.id}`}
            data-state={states ? state : undefined}
            className={`absolute overflow-hidden rounded-lg border-[1.5px] bg-[#111a27] text-left shadow-md transition-opacity ${tone} ${
              isSelected ? 'ring-4 ring-sky-400/25 !border-sky-400' : ''
            } ${interactive ? 'focus:outline-hidden focus-visible:ring-2 focus-visible:ring-emerald-500' : ''} ${compact ? 'flex items-center gap-2 px-2.5' : 'px-3 py-2'}`}
            style={{ left: n.x, top: n.y, width: n.w, height: n.h }}
          >
            {compact ? (
              <>
                <span className="truncate font-mono text-[12px] text-gray-100">{n.id}</span>
                {n.guardLabel && <span className="truncate font-mono text-[11px] text-gray-500">{n.guardLabel}</span>}
              </>
            ) : (
              <>
                <span className="flex items-center gap-1.5 text-[10.5px] font-semibold uppercase tracking-wide text-gray-500">
                  Step {stepNumber(n.id)}
                  {badge?.(n.id)}
                </span>
                <span className="mt-0.5 block truncate font-mono text-[13.5px] font-semibold text-gray-100">{n.id}</span>
                {n.guardLabel ? (
                  <span className="mt-1 inline-block max-w-full truncate rounded border border-emerald-500/40 bg-emerald-500/10 px-1.5 font-mono text-[11px] text-emerald-200">
                    {n.guardLabel}
                  </span>
                ) : returns.length > 0 ? (
                  <span className="mt-1 inline-block max-w-full truncate rounded border border-violet-500/40 bg-violet-500/10 px-1.5 font-mono text-[11px] text-violet-200">
                    returns {returns.join(', ')}
                  </span>
                ) : (
                  <span className="mt-0.5 block truncate text-[11.5px] text-gray-400">{step?.agent}</span>
                )}
              </>
            )}
          </Tag>
        )
      })}

      {children?.(layout)}
    </div>
  )
}
