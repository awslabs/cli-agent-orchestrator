import { useEffect } from 'react'
import { useStore } from '../store'

/** Register only covering overlays, not inline forms or dropdowns. */
export function useModalPresence(open = true) {
  useEffect(() => {
    if (!open) return
    const { acquireModal, releaseModal } = useStore.getState()
    acquireModal()
    return () => releaseModal()
  }, [open])
}
