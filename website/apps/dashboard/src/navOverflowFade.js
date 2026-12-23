import { useEffect, useState } from 'react'

export function navFadesRight(el) {
  if (!el) return false
  const scrollWidth = Number(el.scrollWidth) || 0
  const clientWidth = Number(el.clientWidth) || 0
  const scrollLeft = Number(el.scrollLeft) || 0
  const overflowing = scrollWidth - clientWidth > 1
  const atEnd = scrollLeft + clientWidth >= scrollWidth - 1
  return overflowing && !atEnd
}

// Scroll-state-aware right-edge fade so a clipped nav tab reads as scrollable
// without fading the last tab once it is fully visible (#17143).
export function useNavOverflowFade() {
  const [nav, setNav] = useState(null)
  const [fading, setFading] = useState(false)

  useEffect(() => {
    if (!nav) {
      setFading(false)
      return undefined
    }
    const update = () => setFading(navFadesRight(nav))
    update()
    nav.addEventListener('scroll', update, { passive: true })
    window.addEventListener('resize', update)
    const ro = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(update) : null
    if (ro) ro.observe(nav)
    return () => {
      nav.removeEventListener('scroll', update)
      window.removeEventListener('resize', update)
      if (ro) ro.disconnect()
    }
  }, [nav])

  return { navRef: setNav, fading }
}
