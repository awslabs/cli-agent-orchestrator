// Stand-ins for the @hermes/plugin-sdk components plugin.js imports. Each renders a plain element
// so the tests can find it by role, text, or attribute; props the page passes through (disabled,
// title, onClick, value, ...) reach the DOM unchanged.
import { jsx } from 'react/jsx-runtime'

const plain = tag => ({ children, variant, size, tone, ...rest }) => jsx(tag, { 'data-variant': variant, ...rest, children })

export const Badge = plain('span')
export const Button = plain('button')
// Escape asks the page to close the dialog through onOpenChange(false), as the host dialog does for
// Escape, a click outside and its X; the page decides whether it closes.
export const Dialog = ({ open, onOpenChange, children }) =>
  open
    ? jsx('div', {
        role: 'dialog',
        onKeyDown: e => {
          if (e.key === 'Escape' && onOpenChange) onOpenChange(false)
        },
        children
      })
    : null
export const DialogContent = plain('div')
export const DialogDescription = plain('p')
export const DialogFooter = plain('div')
export const DialogHeader = plain('div')
export const DialogTitle = plain('h2')
export const EmptyState = ({ title, description }) =>
  jsx('div', { 'data-empty-title': title, children: `${title}|${description || ''}` })
export const Input = props => jsx('input', props)
export const Textarea = props => jsx('textarea', props)
export const StatusDot = ({ tone }) => jsx('i', { 'data-tone': tone })
export const ROUTES_AREA = 'routes'
export const SIDEBAR_NAV_AREA = 'nav'
// The SDK's `host`. Empty, as on a Desktop without the multi-machine door: the page is the
// one-machine page. machines.test.mjs fills it in (agents, profileRoutes, requestProfile, ...).
export const host = {}
