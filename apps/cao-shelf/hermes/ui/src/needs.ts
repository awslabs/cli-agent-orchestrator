import { useEffect, useRef, useState } from 'react'
import type { ShelfResponse } from 'shelf-core-ui/types'

/** A session that moves into "needs you" is said once in the live region. The sentence is its own
 *  text, apart from the action notices, and is cleared on the next read without a new one, so a
 *  session that leaves the tier and comes back changes the region again and is said again. The
 *  first read says nothing. A null `shelf` (no read, or one that is not shown) changes nothing. */
export function useNeedsNotice(shelf: ShelfResponse | null): string {
  const [said, setSaid] = useState('')
  const prev = useRef<Set<string> | null>(null)
  useEffect(() => {
    if (!shelf) return
    const now = new Set((shelf.sessions || []).filter(s => s.tier === 'needs_you').map(s => s.name))
    const fresh = prev.current ? [...now].filter(n => !prev.current!.has(n)) : []
    setSaid(fresh.length > 0 ? `${fresh.join(', ')} needs you` : '')
    prev.current = now
  }, [shelf])
  return said
}
