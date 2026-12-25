import { useEffect, useState } from 'react'

export interface ViewportBox {
  /** Height of the part of the page the user can see, in CSS px. */
  height: number
  /** How far the visible part is scrolled down from the layout viewport's top. */
  offsetTop: number
}

function read(): ViewportBox {
  const vv = window.visualViewport
  return vv ? { height: vv.height, offsetTop: vv.offsetTop } : { height: window.innerHeight, offsetTop: 0 }
}

/**
 * The visible part of the page. On iOS the soft keyboard covers the bottom of
 * the layout viewport without resizing it, so `100vh` and `position: fixed;
 * bottom: 0` end up under the keyboard; the visual viewport shrinks instead.
 * A screen sized and placed with this box keeps its bottom bar above the
 * keyboard. Without the API it falls back to the window height.
 */
export function useVisualViewport(): ViewportBox {
  const [box, setBox] = useState(read)
  useEffect(() => {
    const vv = window.visualViewport
    const update = () => setBox(prev => {
      const next = read()
      return next.height === prev.height && next.offsetTop === prev.offsetTop ? prev : next
    })
    vv?.addEventListener('resize', update)
    vv?.addEventListener('scroll', update)
    window.addEventListener('resize', update)
    update()
    return () => {
      vv?.removeEventListener('resize', update)
      vv?.removeEventListener('scroll', update)
      window.removeEventListener('resize', update)
    }
  }, [])
  return box
}
