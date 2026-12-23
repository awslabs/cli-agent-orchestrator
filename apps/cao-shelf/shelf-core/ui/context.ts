import { createContext, useContext } from 'react'
import type { ShelfApi } from './api'

export interface ShelfCtx {
  api: ShelfApi
  disabledReason: string | null
  reasonId: string | undefined
  announce: (msg: string) => void
  refresh: () => void
  now: string
}

export const ShelfContext = createContext<ShelfCtx | null>(null)

export function useShelfCtx(): ShelfCtx {
  const c = useContext(ShelfContext)
  if (!c) throw new Error('ShelfContext missing')
  return c
}
