import { useEffect } from 'react'
import { useStore } from '../store'

export function useModalPresence(open = true) {
  useEffect(() => {
    if (!open) return
    const { acquireModal, releaseModal } = useStore.getState()
    acquireModal()
    return () => releaseModal()
  }, [open])
}
