import { useEffect } from 'react'
import { CheckCircle, Info, X, XCircle } from 'lucide-react'
import { useStore } from '../../store'

/** How long a message stays, the same as the app-wide toast it replaces here. */
export const WORKFLOW_NOTICE_MS = 3000

const STYLES = {
  success: 'border-emerald-700/60 bg-emerald-950 text-emerald-100',
  error: 'border-red-700/60 bg-red-950 text-red-100',
  info: 'border-sky-700/60 bg-sky-950 text-sky-100',
} as const

const ICONS = {
  success: <CheckCircle size={16} aria-hidden="true" />,
  error: <XCircle size={16} aria-hidden="true" />,
  info: <Info size={16} aria-hidden="true" />,
}

/**
 * The Workflows page's message bar, at the top of the page right under the tab row.
 *
 * Workflow messages (a run started, cancelled or resumed, a workflow saved or
 * deleted, an export, and the errors of those actions) show here instead of in
 * the app-wide toast at the bottom right. While this bar is mounted it is
 * registered with the store; on any other tab there is no bar, and a workflow
 * message falls back to the toast. It sits above the builder's modal backdrop,
 * so a message raised while the builder is open stays readable.
 */
export function WorkflowNoticeBar() {
  const notice = useStore(s => s.workflowNotice)
  const hide = useStore(s => s.hideWorkflowNotice)
  const register = useStore(s => s.registerWorkflowNoticeHost)

  useEffect(() => register(), [register])

  useEffect(() => {
    if (!notice) return
    const timer = setTimeout(hide, WORKFLOW_NOTICE_MS)
    return () => clearTimeout(timer)
  }, [notice, hide])

  if (!notice) return null
  return (
    <div
      role={notice.type === 'error' ? 'alert' : 'status'}
      data-testid="workflow-notice"
      data-type={notice.type}
      className={`relative z-[55] mb-4 flex items-start gap-2 rounded-lg border px-3 py-2 text-sm shadow-lg ${STYLES[notice.type]}`}
    >
      <span className="mt-0.5 shrink-0">{ICONS[notice.type]}</span>
      <span className="min-w-0 flex-1 whitespace-pre-line break-words">{notice.message}</span>
      <button
        type="button"
        onClick={hide}
        aria-label="Dismiss message"
        className="shrink-0 rounded p-0.5 opacity-70 hover:opacity-100"
      >
        <X size={14} aria-hidden="true" />
      </button>
    </div>
  )
}
