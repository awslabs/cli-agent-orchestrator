import { createElement, type ReactNode } from 'react'

function wrap(tag: string) {
  return function Wrapped({ children, variant: _v, size: _s, tone: _t, ...rest }: Record<string, unknown> & { children?: ReactNode }) {
    return createElement(tag, rest, children)
  }
}

export const Badge = wrap('span')
export const Button = wrap('button')
export function Dialog({ open, children }: { open: boolean; onOpenChange?: (v: boolean) => void; children?: ReactNode }) {
  return open ? <div role="dialog">{children}</div> : null
}
export const DialogContent = wrap('div')
export const DialogDescription = wrap('p')
export const DialogFooter = wrap('div')
export const DialogHeader = wrap('div')
export const DialogTitle = wrap('h2')
export function EmptyState({ title, description }: { title: string; description?: string }) {
  return <div data-empty-title={title}>{title}|{description || ''}</div>
}
export function Input(props: Record<string, unknown>) {
  return createElement('input', props)
}
export function Textarea(props: Record<string, unknown>) {
  return createElement('textarea', props)
}
export function StatusDot({ tone }: { tone: string }) {
  return <i data-tone={tone} />
}
export const ROUTES_AREA = 'routes'
export const SIDEBAR_NAV_AREA = 'nav'
// the SDK's `host`; the unit tests pass their own host to the adapter, this one is only read by getHost()
export const host: Record<string, unknown> = { stub: true }
