declare module '@hermes/plugin-sdk' {
  import type { FC, ReactNode, InputHTMLAttributes, TextareaHTMLAttributes } from 'react'

  export const Badge: FC<{ variant?: string; children?: ReactNode; title?: string } & Record<string, unknown>>
  export const Button: FC<{ variant?: string; size?: string; disabled?: boolean; title?: string; type?: string; onClick?: () => void; children?: ReactNode } & Record<string, unknown>>
  export const Dialog: FC<{ open: boolean; onOpenChange?: (open: boolean) => void; children?: ReactNode }>
  export const DialogContent: FC<{ children?: ReactNode }>
  export const DialogDescription: FC<{ children?: ReactNode }>
  export const DialogFooter: FC<{ children?: ReactNode }>
  export const DialogHeader: FC<{ children?: ReactNode }>
  export const DialogTitle: FC<{ children?: ReactNode }>
  export const EmptyState: FC<{ title: string; description?: string }>
  export const Input: FC<InputHTMLAttributes<HTMLInputElement>>
  export const Textarea: FC<TextareaHTMLAttributes<HTMLTextAreaElement>>
  export const StatusDot: FC<{ tone: string }>
  /** The desktop host API; the page reads only the members typed in src/machines.ts (HermesHost). */
  export const host: unknown
  export const ROUTES_AREA: string
  export const SIDEBAR_NAV_AREA: string
}
