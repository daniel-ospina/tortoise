import { afterEach, beforeEach, describe, expect, test } from 'vitest'
import { cleanup, fireEvent, render } from '@testing-library/react'
import { useNavOverflowFade } from './navOverflowFade.js'

function NavProbe() {
  const { navRef, fading } = useNavOverflowFade()
  return <nav ref={navRef} className={fading ? 'nav-fade-right' : undefined} />
}

const originalMetrics = {}
for (const prop of ['scrollWidth', 'clientWidth', 'scrollLeft']) {
  originalMetrics[prop] = Object.getOwnPropertyDescriptor(HTMLElement.prototype, prop)
}

let metrics = { scrollWidth: 0, clientWidth: 0, scrollLeft: 0 }

beforeEach(() => {
  metrics = { scrollWidth: 0, clientWidth: 0, scrollLeft: 0 }
  for (const prop of ['scrollWidth', 'clientWidth', 'scrollLeft']) {
    Object.defineProperty(HTMLElement.prototype, prop, {
      configurable: true,
      get: () => metrics[prop],
    })
  }
})

afterEach(() => {
  cleanup()
  for (const [prop, descriptor] of Object.entries(originalMetrics)) {
    if (descriptor) Object.defineProperty(HTMLElement.prototype, prop, descriptor)
    else delete HTMLElement.prototype[prop]
  }
})

describe('nav overflow fade', () => {
  test('#17143: fades the nav right edge only while tabs overflow and more remain off-screen', () => {
    metrics = { scrollWidth: 300, clientWidth: 320, scrollLeft: 0 }
    const fits = render(<NavProbe />)
    const fitsNav = fits.container.querySelector('nav')
    expect(fitsNav.className).not.toContain('nav-fade-right')

    cleanup()
    metrics = { scrollWidth: 500, clientWidth: 300, scrollLeft: 0 }
    const scrolling = render(<NavProbe />)
    const nav = scrolling.container.querySelector('nav')
    expect(nav.className).toContain('nav-fade-right')

    metrics.scrollLeft = 200
    fireEvent.scroll(nav)
    expect(nav.className).not.toContain('nav-fade-right')

    metrics.scrollLeft = 50
    fireEvent.scroll(nav)
    expect(nav.className).toContain('nav-fade-right')
  })
})
