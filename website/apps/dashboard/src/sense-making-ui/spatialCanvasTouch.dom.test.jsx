import { afterEach, beforeAll, describe, expect, test, vi } from 'vitest'
import tokensCss from './tokens.css?raw'
import { act, cleanup, fireEvent, render } from '@testing-library/react'
import { SpatialCanvas } from './SpatialCanvas.jsx'

// jsdom has no PointerEvent constructor; fireEvent falls back to Event, which
// drops pointerId/pointerType/clientX. A minimal MouseEvent-based polyfill
// keeps those fields so React's synthetic pointer events see them.
beforeAll(() => {
  if (typeof window.PointerEvent === 'undefined') {
    class PointerEventPolyfill extends MouseEvent {
      constructor(type, params = {}) {
        super(type, params)
        this.pointerId = params.pointerId ?? 0
        this.pointerType = params.pointerType ?? 'mouse'
        this.isPrimary = params.isPrimary ?? false
      }
    }
    window.PointerEvent = PointerEventPolyfill
    globalThis.PointerEvent = PointerEventPolyfill
  }
})

afterEach(() => {
  cleanup()
})

const layout = { width: 1200, height: 800, nodes: [], edges: [], focalIds: [] }

function parseTransform(worldEl) {
  const match = /translate\(([-\d.]+)px,\s*([-\d.]+)px\)\s*scale\(([-\d.]+)\)/.exec(
    worldEl.style.transform,
  )
  if (!match) throw new Error(`unexpected transform: ${worldEl.style.transform}`)
  return { x: Number(match[1]), y: Number(match[2]), k: Number(match[3]) }
}

function renderCanvas(props = {}) {
  const onNodeClick = vi.fn()
  const onBackgroundClick = vi.fn()
  const utils = render(
    <SpatialCanvas layout={layout} onBackgroundClick={onBackgroundClick} {...props}>
      <div className="sm-node" onClick={onNodeClick}>
        Card node
      </div>
    </SpatialCanvas>,
  )
  const canvas = utils.container.querySelector('.sm-canvas')
  const world = utils.container.querySelector('.sm-world')
  const node = utils.container.querySelector('.sm-node')
  return { ...utils, canvas, world, node, onNodeClick, onBackgroundClick }
}

function down(el, { id, x, y, type = 'touch', button = 0 }) {
  fireEvent.pointerDown(el, {
    pointerId: id,
    clientX: x,
    clientY: y,
    pointerType: type,
    button,
    isPrimary: id === 1,
  })
}

function move(el, { id, x, y, type = 'touch' }) {
  fireEvent.pointerMove(el, {
    pointerId: id,
    clientX: x,
    clientY: y,
    pointerType: type,
    buttons: 1,
  })
}

function up(el, { id, x, y, type = 'touch' }) {
  fireEvent.pointerUp(el, {
    pointerId: id,
    clientX: x,
    clientY: y,
    pointerType: type,
    button: 0,
  })
}

describe('SpatialCanvas mobile touch gestures', () => {
  test('tokens.css disables browser touch gestures on the canvas and sizes touch controls', () => {
    const css = tokensCss
    const canvasRule = /\.sm-canvas\s*\{([^}]*)\}/.exec(css)
    expect(canvasRule).toBeTruthy()
    expect(canvasRule[1]).toMatch(/touch-action:\s*none/)
    expect(canvasRule[1]).toMatch(/-webkit-user-select:\s*none/)

    const mobileBlock = /@media\s*\(max-width:\s*720px\)\s*\{([\s\S]*?)\n\}/.exec(css)
    expect(mobileBlock).toBeTruthy()
    expect(mobileBlock[1]).toMatch(/height:\s*clamp\(380px,\s*calc\(100dvh - 220px\),\s*740px\)/)
    expect(mobileBlock[1]).toMatch(/min-width:\s*40px/)
    expect(mobileBlock[1]).toMatch(/min-height:\s*40px/)
    expect(css).toMatch(/touch-action:\s*manipulation/)
  })

  test('background drag pans the view and an empty-background tap fires onBackgroundClick', () => {
    const { canvas, world, onBackgroundClick } = renderCanvas()
    const before = parseTransform(world)

    down(canvas, { id: 1, x: 100, y: 100, type: 'mouse' })
    move(canvas, { id: 1, x: 130, y: 120, type: 'mouse' })
    up(canvas, { id: 1, x: 130, y: 120, type: 'mouse' })

    const after = parseTransform(world)
    expect(after.x).toBe(before.x + 30)
    expect(after.y).toBe(before.y + 20)
    expect(onBackgroundClick).not.toHaveBeenCalled()

    down(canvas, { id: 2, x: 50, y: 50, type: 'touch' })
    up(canvas, { id: 2, x: 50, y: 50, type: 'touch' })
    expect(onBackgroundClick).toHaveBeenCalledTimes(1)
  })

  test('a mouse drag that leaves the canvas before the threshold still pans', () => {
    const { canvas, world } = renderCanvas()
    const before = parseTransform(world)

    const outside = document.createElement('div')
    document.body.appendChild(outside)
    try {
      down(canvas, { id: 1, x: 100, y: 100, type: 'mouse' })
      move(outside, { id: 1, x: 150, y: 130, type: 'mouse' })
      expect(parseTransform(world).x).toBe(before.x + 50)
      expect(parseTransform(world).y).toBe(before.y + 30)
      up(outside, { id: 1, x: 150, y: 130, type: 'mouse' })
      expect(canvas.className).not.toContain('is-dragging')
    } finally {
      outside.remove()
    }
  })

  test('dragging from a card pans the view and suppresses the click, while a card tap keeps it', () => {
    const { canvas, world, node, onNodeClick, onBackgroundClick } = renderCanvas()
    const before = parseTransform(world)

    down(node, { id: 1, x: 200, y: 150, type: 'touch' })
    move(canvas, { id: 1, x: 230, y: 160, type: 'touch' })
    up(canvas, { id: 1, x: 230, y: 160, type: 'touch' })

    const after = parseTransform(world)
    expect(after.x).toBe(before.x + 30)
    expect(after.y).toBe(before.y + 10)

    // The synthetic click that follows a drag must be swallowed.
    fireEvent.click(node, { detail: 1 })
    expect(onNodeClick).not.toHaveBeenCalled()
    expect(onBackgroundClick).not.toHaveBeenCalled()

    // A tap (below threshold) on the card still selects it.
    down(node, { id: 2, x: 200, y: 150, type: 'touch' })
    up(node, { id: 2, x: 202, y: 151, type: 'touch' })
    fireEvent.click(node, { detail: 1 })
    expect(onNodeClick).toHaveBeenCalledTimes(1)
    expect(onBackgroundClick).not.toHaveBeenCalled()
  })

  test('two-finger pinch zooms around the midpoint and hands off to one finger without a jump', () => {
    const { canvas, world } = renderCanvas()
    expect(parseTransform(world).k).toBeCloseTo(0.7, 5)

    down(canvas, { id: 1, x: 100, y: 100, type: 'touch' })
    down(canvas, { id: 2, x: 200, y: 100, type: 'touch' })
    // Spread symmetrically around midpoint (150, 100): distance 100 -> 200 (2x).
    move(canvas, { id: 1, x: 50, y: 100, type: 'touch' })
    move(canvas, { id: 2, x: 250, y: 100, type: 'touch' })

    const pinched = parseTransform(world)
    expect(pinched.k).toBeCloseTo(1.4, 5)

    // Lift one finger; the surviving finger continues panning from the live view.
    up(canvas, { id: 2, x: 250, y: 100, type: 'touch' })
    const afterLift = parseTransform(world)
    expect(afterLift.x).toBe(pinched.x)
    expect(afterLift.y).toBe(pinched.y)
    expect(afterLift.k).toBeCloseTo(pinched.k, 5)

    move(canvas, { id: 1, x: 60, y: 110, type: 'touch' })
    const panned = parseTransform(world)
    expect(panned.x).toBe(afterLift.x + 10)
    expect(panned.y).toBe(afterLift.y + 10)
    expect(panned.k).toBeCloseTo(afterLift.k, 5)

    up(canvas, { id: 1, x: 60, y: 110, type: 'touch' })
  })

  test('a bubbled lostpointercapture from a card (implicit capture transfer) does not cancel the drag', () => {
    const { canvas, world, node } = renderCanvas()
    const before = parseTransform(world)

    down(node, { id: 1, x: 200, y: 150, type: 'touch' })
    move(canvas, { id: 1, x: 230, y: 150, type: 'touch' })
    // The canvas takes capture at the threshold, so the card loses its implicit capture.
    fireEvent.lostPointerCapture(node, { pointerId: 1, pointerType: 'touch' })
    move(canvas, { id: 1, x: 260, y: 150, type: 'touch' })
    up(canvas, { id: 1, x: 260, y: 150, type: 'touch' })

    expect(parseTransform(world).x).toBe(before.x + 60)
  })

  test('a pointer released off-canvas before moving clears the gesture state', () => {
    const { canvas, world } = renderCanvas()
    const before = parseTransform(world)

    down(canvas, { id: 1, x: 100, y: 100, type: 'mouse' })
    fireEvent.pointerUp(document.body, { pointerId: 1, clientX: 100, clientY: 100, pointerType: 'mouse' })
    expect(canvas.className).not.toContain('is-dragging')

    move(canvas, { id: 1, x: 140, y: 140, type: 'mouse' })
    expect(parseTransform(world)).toEqual(before)
  })

  test('a control tap immediately after a pinch is not swallowed by click suppression', () => {
    const { canvas, world } = renderCanvas()

    down(canvas, { id: 1, x: 100, y: 100, type: 'touch' })
    down(canvas, { id: 2, x: 200, y: 100, type: 'touch' })
    move(canvas, { id: 1, x: 50, y: 100, type: 'touch' })
    move(canvas, { id: 2, x: 250, y: 100, type: 'touch' })
    up(canvas, { id: 1, x: 50, y: 100, type: 'touch' })
    up(canvas, { id: 2, x: 250, y: 100, type: 'touch' })
    expect(parseTransform(world).k).toBeCloseTo(1.4, 5)

    const zoomOut = canvas.querySelector('.sm-zoom-btn')
    down(zoomOut, { id: 3, x: 10, y: 10, type: 'touch', button: 0 })
    up(zoomOut, { id: 3, x: 10, y: 10, type: 'touch' })
    fireEvent.click(zoomOut)
    expect(parseTransform(world).k).toBeLessThan(1.4)
  })

  test('a long drag still suppresses the trailing card click', () => {
    vi.useFakeTimers()
    try {
      const { canvas, node, onNodeClick } = renderCanvas()
      down(node, { id: 1, x: 200, y: 150, type: 'touch' })
      move(canvas, { id: 1, x: 230, y: 160, type: 'touch' })
      vi.advanceTimersByTime(700)
      move(canvas, { id: 1, x: 240, y: 165, type: 'touch' })
      up(canvas, { id: 1, x: 240, y: 165, type: 'touch' })
      fireEvent.click(node, { detail: 1 })
      expect(onNodeClick).not.toHaveBeenCalled()
    } finally {
      vi.useRealTimers()
    }
  })

  test('pinch anchors on the canvas-local midpoint when the canvas is offset in the viewport', () => {
    const { canvas, world } = renderCanvas()
    canvas.getBoundingClientRect = () => ({
      left: 100,
      top: 50,
      width: 900,
      height: 520,
      right: 1000,
      bottom: 570,
    })
    const before = parseTransform(world)

    // Fingers midpoint at client (250, 150) -> local (150, 100).
    down(canvas, { id: 1, x: 200, y: 150, type: 'touch' })
    down(canvas, { id: 2, x: 300, y: 150, type: 'touch' })
    move(canvas, { id: 1, x: 150, y: 150, type: 'touch' })
    move(canvas, { id: 2, x: 350, y: 150, type: 'touch' })

    const after = parseTransform(world)
    const ratio = after.k / before.k
    expect(after.k).toBeCloseTo(before.k * 2, 5)
    // The local anchor (150, 100) stays fixed: x' = 150 - (150 - x0) * ratio.
    expect(after.x).toBe(Math.round(150 - (150 - before.x) * ratio))
    expect(after.y).toBe(Math.round(100 - (100 - before.y) * ratio))
    up(canvas, { id: 1, x: 150, y: 150, type: 'touch' })
    up(canvas, { id: 2, x: 350, y: 150, type: 'touch' })
  })

  test('a touch flick coasts with momentum and a new press stops it', () => {
    vi.useFakeTimers()
    try {
      const { canvas, world } = renderCanvas()
      down(canvas, { id: 1, x: 100, y: 100, type: 'touch' })
      vi.advanceTimersByTime(16)
      move(canvas, { id: 1, x: 200, y: 100, type: 'touch' })
      vi.advanceTimersByTime(16)
      move(canvas, { id: 1, x: 300, y: 100, type: 'touch' })
      const beforeUp = parseTransform(world)
      up(canvas, { id: 1, x: 300, y: 100, type: 'touch' })
      act(() => {
        vi.advanceTimersByTime(64)
      })
      const coasted = parseTransform(world)
      expect(coasted.x).toBeGreaterThan(beforeUp.x)

      down(canvas, { id: 2, x: 100, y: 100, type: 'touch' })
      const stopped = parseTransform(world)
      act(() => {
        vi.advanceTimersByTime(200)
      })
      expect(parseTransform(world)).toEqual(stopped)
      up(canvas, { id: 2, x: 100, y: 100, type: 'touch' })
    } finally {
      vi.useRealTimers()
    }
  })

  test('sub-threshold two-finger jitter neither moves the view nor disables auto-fit', () => {
    const customLayout = {
      width: 1200,
      height: 800,
      focalIds: ['a'],
      nodes: [
        { id: 'a', x: 40, y: 40, w: 120, h: 60, title: 'A' },
        { id: 'b', x: 900, y: 600, w: 120, h: 60, title: 'B' },
      ],
      edges: [],
    }
    const { canvas, world, rerender } = renderCanvas({ layout: customLayout, focalKey: 'a' })
    const before = parseTransform(world)

    down(canvas, { id: 1, x: 200, y: 150, type: 'touch' })
    down(canvas, { id: 2, x: 300, y: 150, type: 'touch' })
    move(canvas, { id: 1, x: 201, y: 151, type: 'touch' })
    move(canvas, { id: 2, x: 299, y: 149, type: 'touch' })
    up(canvas, { id: 1, x: 201, y: 151, type: 'touch' })
    up(canvas, { id: 2, x: 299, y: 149, type: 'touch' })
    expect(parseTransform(world)).toEqual(before)

    rerender(
      <SpatialCanvas
        layout={{ ...customLayout, focalIds: ['b'] }}
        focalKey="b"
      >
        <div className="sm-node">Card node</div>
      </SpatialCanvas>,
    )
    expect(parseTransform(world)).not.toEqual(before)
  })

  test('momentum is disabled under prefers-reduced-motion', () => {
    vi.useFakeTimers()
    const originalMatchMedia = window.matchMedia
    window.matchMedia = () => ({ matches: true })
    try {
      const { canvas, world } = renderCanvas()
      down(canvas, { id: 1, x: 100, y: 100, type: 'touch' })
      vi.advanceTimersByTime(16)
      move(canvas, { id: 1, x: 200, y: 100, type: 'touch' })
      vi.advanceTimersByTime(16)
      move(canvas, { id: 1, x: 300, y: 100, type: 'touch' })
      up(canvas, { id: 1, x: 300, y: 100, type: 'touch' })
      const atRelease = parseTransform(world)
      act(() => {
        vi.advanceTimersByTime(64)
      })
      expect(parseTransform(world)).toEqual(atRelease)
    } finally {
      window.matchMedia = originalMatchMedia
      vi.useRealTimers()
    }
  })

  test('pointercancel and lostpointercapture clean up gesture state', () => {
    const { canvas, world } = renderCanvas()

    down(canvas, { id: 1, x: 100, y: 100, type: 'touch' })
    move(canvas, { id: 1, x: 160, y: 140, type: 'touch' })
    expect(canvas.className).toContain('is-dragging')
    const afterDrag = parseTransform(world)

    fireEvent.pointerCancel(canvas, { pointerId: 1, pointerType: 'touch' })
    expect(canvas.className).not.toContain('is-dragging')
    move(canvas, { id: 1, x: 220, y: 200, type: 'touch' })
    expect(parseTransform(world)).toEqual(afterDrag)

    down(canvas, { id: 2, x: 100, y: 100, type: 'touch' })
    move(canvas, { id: 2, x: 150, y: 130, type: 'touch' })
    expect(canvas.className).toContain('is-dragging')
    const afterSecondDrag = parseTransform(world)

    fireEvent.lostPointerCapture(canvas, { pointerId: 2, pointerType: 'touch' })
    expect(canvas.className).not.toContain('is-dragging')
    move(canvas, { id: 2, x: 200, y: 180, type: 'touch' })
    expect(parseTransform(world)).toEqual(afterSecondDrag)
  })
})
