import { useCallback, useEffect, useRef, useState } from 'react'
import { SpatialEdges } from './SpatialEdges.jsx'
import {
  MAX_ZOOM,
  MIN_ZOOM,
  READABLE_ZOOM,
  clamp,
  computeInitialViewport,
} from './layoutEngine.js'

const DEFAULT_ROOM = { width: 900, height: 520 }

// Controls that must keep their native tap/type behaviour; a drag starting on
// any of these never becomes a canvas pan.
const CONTROL_SELECTOR = '.sm-zoombar, .sm-pick-bar, input, select, textarea, a, button'
// Surfaces where a press can start a pan but a short tap still activates the
// card/edge (drag-vs-tap is decided by the movement threshold).
const CARD_SELECTOR = '.sm-node, .sm-edge-pill, .sm-stub'

const TOUCH_THRESHOLD_PX = 6
const MOUSE_THRESHOLD_PX = 4

function dragThreshold(pointerType) {
  return pointerType === 'touch' ? TOUCH_THRESHOLD_PX : MOUSE_THRESHOLD_PX
}

function prefersReducedMotion() {
  return (
    typeof window !== 'undefined'
    && typeof window.matchMedia === 'function'
    && window.matchMedia('(prefers-reduced-motion: reduce)').matches
  )
}

function nowMs() {
  return typeof performance !== 'undefined' && typeof performance.now === 'function'
    ? performance.now()
    : Date.now()
}

export function SpatialCanvas({
  layout,
  focalKey = '',
  focusLineage = null,
  selectedEdgeId = null,
  pickMode = null,
  canWrite = false,
  compactPills = false,
  minInitialZoom = READABLE_ZOOM,
  onSelectEdge = null,
  onMitigateEdge = null,
  onBackgroundClick = null,
  ariaLabel = 'Knowledge graph canvas',
  children = null,
}) {
  const vpRef = useRef(null)
  // pointerId -> { x, y, pointerType } for every active pointer on the canvas
  const pointersRef = useRef(new Map())
  // Single-pointer pan gesture state
  const panRef = useRef(null)
  // Two-pointer pinch gesture state
  const pinchRef = useRef(null)
  const momentumRef = useRef(null)
  const suppressClickRef = useRef(false)
  const suppressTimerRef = useRef(null)
  const moveHandlerRef = useRef(null)
  const roomRef = useRef(DEFAULT_ROOM)
  const lastFocalKeyRef = useRef(focalKey)
  const userAdjustedRef = useRef(false)

  const [room, setRoom] = useState(DEFAULT_ROOM)
  const [dragging, setDragging] = useState(false)
  const [view, setView] = useState(() =>
    computeInitialViewport({
      layout,
      roomWidth: DEFAULT_ROOM.width,
      roomHeight: DEFAULT_ROOM.height,
      readableZoom: minInitialZoom,
    }),
  )
  // viewRef is the synchronous source of truth for pointer handlers, which can
  // fire faster than React commits state.
  const viewRef = useRef(view)

  const commitView = useCallback((next) => {
    viewRef.current = next
    setView(next)
  }, [])

  const cancelMomentum = useCallback(() => {
    if (momentumRef.current?.raf != null && typeof cancelAnimationFrame === 'function') {
      cancelAnimationFrame(momentumRef.current.raf)
    }
    momentumRef.current = null
  }, [])

  const clearSuppressClick = useCallback(() => {
    if (suppressTimerRef.current != null) {
      clearTimeout(suppressTimerRef.current)
      suppressTimerRef.current = null
    }
    suppressClickRef.current = false
  }, [])

  // Suppression always carries a short timeout that each move refreshes, so a
  // long drag stays suppressed and no path can leave the flag armed forever.
  const holdSuppressClick = useCallback(() => {
    suppressClickRef.current = true
    if (suppressTimerRef.current != null) clearTimeout(suppressTimerRef.current)
    suppressTimerRef.current = setTimeout(() => {
      suppressClickRef.current = false
      suppressTimerRef.current = null
    }, 600)
  }, [])

  const fitToView = useCallback(() => {
    cancelMomentum()
    const r = roomRef.current
    userAdjustedRef.current = false
    commitView(
      computeInitialViewport({
        layout,
        roomWidth: r.width,
        roomHeight: r.height,
        readableZoom: minInitialZoom,
      }),
    )
  }, [layout, minInitialZoom, cancelMomentum, commitView])

  // Track viewport size cleanly without breaking jsdom where ResizeObserver may be absent
  useEffect(() => {
    const el = vpRef.current
    if (!el) return undefined
    const update = () => {
      const rect = el.getBoundingClientRect()
      if (rect.width > 0 && rect.height > 0) {
        const next = { width: Math.round(rect.width), height: Math.round(rect.height) }
        roomRef.current = next
        setRoom(next)
      }
    }
    update()
    if (typeof ResizeObserver === 'undefined') return undefined
    const obs = new ResizeObserver(update)
    obs.observe(el)
    return () => obs.disconnect()
  }, [])

  // Auto-fit when switching focal entity/mode, and while camera hasn't been manually moved
  useEffect(() => {
    if (lastFocalKeyRef.current !== focalKey) {
      lastFocalKeyRef.current = focalKey
      userAdjustedRef.current = false
    }
    if (!userAdjustedRef.current) {
      commitView(
        computeInitialViewport({
          layout,
          roomWidth: room.width,
          roomHeight: room.height,
          readableZoom: minInitialZoom,
        }),
      )
    }
  }, [focalKey, room.width, room.height, layout, minInitialZoom, commitView])

  useEffect(() => {
    if (!pickMode?.active) return undefined
    const onKeyDown = (ev) => {
      if (ev.key === 'Escape') {
        pickMode.onCancel?.()
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [pickMode])

  // Full gesture cleanup on unmount
  useEffect(
    () => () => {
      cancelMomentum()
      if (suppressTimerRef.current != null) clearTimeout(suppressTimerRef.current)
      pointersRef.current.clear()
      panRef.current = null
      pinchRef.current = null
    },
    [cancelMomentum],
  )

  // A mouse pressed near the canvas edge can leave the canvas before the drag
  // threshold is crossed (capture is only taken once the drag starts). Track
  // moves outside the canvas while a press is active, and clear any pointer
  // that never reaches our pointerup.
  useEffect(() => {
    const onWindowPointerEnd = (ev) => {
      if (!pointersRef.current.has(ev.pointerId)) return
      pointersRef.current.delete(ev.pointerId)
      cancelMomentum()
      clearSuppressClick()
      panRef.current = null
      pinchRef.current = null
      setDragging(false)
    }
    const onWindowPointerMove = (ev) => {
      const el = vpRef.current
      if (!el) return
      if (ev.target && el.contains(ev.target)) return
      moveHandlerRef.current?.(ev, el)
    }
    window.addEventListener('pointerup', onWindowPointerEnd)
    window.addEventListener('pointercancel', onWindowPointerEnd)
    window.addEventListener('pointermove', onWindowPointerMove)
    return () => {
      window.removeEventListener('pointerup', onWindowPointerEnd)
      window.removeEventListener('pointercancel', onWindowPointerEnd)
      window.removeEventListener('pointermove', onWindowPointerMove)
    }
  }, [cancelMomentum, clearSuppressClick])

  function adjustZoom(factor) {
    cancelMomentum()
    userAdjustedRef.current = true
    const prev = viewRef.current
    const nextK = clamp(Math.round(prev.k * factor * 100) / 100, MIN_ZOOM, MAX_ZOOM)
    const ratio = nextK / prev.k
    const cx = roomRef.current.width / 2
    const cy = roomRef.current.height / 2
    commitView({
      k: nextK,
      x: Math.round(cx - (cx - prev.x) * ratio),
      y: Math.round(cy - (cy - prev.y) * ratio),
    })
  }

  function capturePointer(el, pointerId) {
    try {
      el.setPointerCapture?.(pointerId)
    } catch {
      // Ignore synthetic events / jsdom where capture is unavailable
    }
  }

  function canvasOrigin() {
    const rect = vpRef.current?.getBoundingClientRect?.()
    return { left: rect?.left || 0, top: rect?.top || 0 }
  }

  function beginPinch(ids, moved = Boolean(pinchRef.current?.moved)) {
    const a = pointersRef.current.get(ids[0])
    const b = pointersRef.current.get(ids[1])
    if (!a || !b) return
    const cur = viewRef.current
    const { left, top } = canvasOrigin()
    pinchRef.current = {
      ids: [ids[0], ids[1]],
      // Anchor in canvas-local coordinates; view.x/y are relative to the canvas.
      m0: { x: (a.x + b.x) / 2 - left, y: (a.y + b.y) / 2 - top },
      dist0: Math.max(1, Math.hypot(b.x - a.x, b.y - a.y)),
      k0: cur.k,
      x0: cur.x,
      y0: cur.y,
      moved,
    }
    panRef.current = null
  }

  // Anchor a fresh single-pointer pan at the pointer's current location and the
  // live viewport — used for the 2->1 finger handoff so the map never jumps.
  function makePanFromPointer(id, pt, { moved, startedOnNode }) {
    const cur = viewRef.current
    return {
      id,
      sx: pt.x,
      sy: pt.y,
      vx: cur.x,
      vy: cur.y,
      pointerType: pt.pointerType,
      startedOnNode,
      moved,
      lastX: pt.x,
      lastY: pt.y,
      lastT: nowMs(),
      velX: 0,
      velY: 0,
    }
  }

  function startMomentum(velX, velY) {
    cancelMomentum()
    if (prefersReducedMotion()) return
    if (Math.hypot(velX, velY) < 0.05) return
    if (typeof requestAnimationFrame !== 'function') return
    const speed = Math.hypot(velX, velY)
    const capped = speed > 1.2 ? 1.2 / speed : 1
    const start = viewRef.current
    let fx = start.x
    let fy = start.y
    let vx = velX * capped
    let vy = velY * capped
    let last = nowMs()
    const token = { raf: null }
    momentumRef.current = token
    const step = (now) => {
      if (momentumRef.current !== token) return
      const dt = Math.min(32, Math.max(1, now - last))
      last = now
      const decay = Math.pow(0.9, dt / 16)
      vx *= decay
      vy *= decay
      if (Math.hypot(vx, vy) < 0.02) {
        momentumRef.current = null
        return
      }
      fx += vx * dt
      fy += vy * dt
      userAdjustedRef.current = true
      commitView({
        ...viewRef.current,
        x: Math.round(fx),
        y: Math.round(fy),
      })
      token.raf = requestAnimationFrame(step)
    }
    token.raf = requestAnimationFrame(step)
  }

  function resetGesture({ keepDragState = false } = {}) {
    panRef.current = null
    pinchRef.current = null
    if (!keepDragState) {
      setDragging(false)
    }
  }

  function handlePointerDown(ev) {
    // Any pointerdown ends a coasting glide / pending click suppression, even
    // when the press itself is a control tap or a non-primary mouse button.
    cancelMomentum()
    clearSuppressClick()
    // `button` is only meaningful for mouse; touch/pen report -1 or 0.
    if ((ev.pointerType || 'mouse') === 'mouse' && ev.button !== 0) return
    if (ev.target?.closest?.(CONTROL_SELECTOR)) return

    const pointerType = ev.pointerType || 'mouse'
    const point = { x: ev.clientX, y: ev.clientY, pointerType }
    pointersRef.current.set(ev.pointerId, point)

    const activeIds = [...pointersRef.current.keys()]
    if (activeIds.length >= 2) {
      beginPinch(activeIds.slice(0, 2))
      for (const id of activeIds) capturePointer(ev.currentTarget, id)
      setDragging(true)
      return
    }

    const startedOnNode = Boolean(ev.target?.closest?.(CARD_SELECTOR))
    panRef.current = makePanFromPointer(ev.pointerId, point, {
      moved: false,
      startedOnNode,
    })
    // Background presses can capture immediately (no card click to preserve);
    // card presses defer capture so a tap still reaches the card's click.
    if (!startedOnNode) capturePointer(ev.currentTarget, ev.pointerId)
    setDragging(true)
  }

  function handlePointerMove(ev) {
    applyPointerMove(ev, ev.currentTarget)
  }

  function applyPointerMove(ev, canvasEl) {
    const point = pointersRef.current.get(ev.pointerId)
    if (!point) return
    point.x = ev.clientX
    point.y = ev.clientY

    const pinch = pinchRef.current
    if (pinch) {
      const a = pointersRef.current.get(pinch.ids[0])
      const b = pointersRef.current.get(pinch.ids[1])
      if (!a || !b) {
        resetGesture()
        return
      }
      const dist = Math.max(1, Math.hypot(b.x - a.x, b.y - a.y))
      const { left, top } = canvasOrigin()
      const mid = { x: (a.x + b.x) / 2 - left, y: (a.y + b.y) / 2 - top }
      if (
        !pinch.moved
        && (Math.hypot(mid.x - pinch.m0.x, mid.y - pinch.m0.y) > 3
          || Math.abs(dist - pinch.dist0) > TOUCH_THRESHOLD_PX)
      ) {
        pinch.moved = true
      }
      if (!pinch.moved) return
      holdSuppressClick()
      const nextK = clamp(pinch.k0 * (dist / pinch.dist0), MIN_ZOOM, MAX_ZOOM)
      const ratio = nextK / pinch.k0
      userAdjustedRef.current = true
      commitView({
        k: nextK,
        x: Math.round(mid.x - (pinch.m0.x - pinch.x0) * ratio),
        y: Math.round(mid.y - (pinch.m0.y - pinch.y0) * ratio),
      })
      return
    }

    const pan = panRef.current
    if (!pan || pan.id !== ev.pointerId) return
    const dx = ev.clientX - pan.sx
    const dy = ev.clientY - pan.sy
    if (!pan.moved && Math.hypot(dx, dy) > dragThreshold(pan.pointerType)) {
      pan.moved = true
      capturePointer(canvasEl, pan.id)
    }
    if (!pan.moved) return
    holdSuppressClick()

    userAdjustedRef.current = true
    commitView({
      ...viewRef.current,
      x: Math.round(pan.vx + dx),
      y: Math.round(pan.vy + dy),
    })

    if (pan.pointerType === 'touch') {
      const now = nowMs()
      const dt = now - pan.lastT
      if (dt > 0) {
        pan.velX = pan.velX * 0.7 + ((ev.clientX - pan.lastX) / dt) * 0.3
        pan.velY = pan.velY * 0.7 + ((ev.clientY - pan.lastY) / dt) * 0.3
        pan.lastX = ev.clientX
        pan.lastY = ev.clientY
        pan.lastT = now
      }
    }
  }

  function handlePointerUp(ev) {
    if (!pointersRef.current.has(ev.pointerId)) return
    pointersRef.current.delete(ev.pointerId)

    const pinch = pinchRef.current
    if (pinch && pinch.ids.includes(ev.pointerId)) {
      const remaining = [...pointersRef.current.entries()]
      if (remaining.length >= 2) {
        beginPinch(remaining.slice(0, 2).map(([id]) => id), pinch.moved)
        return
      }
      if (remaining.length === 1) {
        // 2->1 handoff: keep the live viewport and re-anchor on the surviving finger.
        const [id, pt] = remaining[0]
        pinchRef.current = null
        panRef.current = makePanFromPointer(id, pt, { moved: true, startedOnNode: true })
        return
      }
      const pinchMoved = pinch.moved
      pinchRef.current = null
      resetGesture()
      if (pinchMoved) holdSuppressClick()
      return
    }

    const pan = panRef.current
    if (pan && pan.id === ev.pointerId) {
      panRef.current = null
      setDragging(false)
      if (!pan.moved) {
        if (!pan.startedOnNode) onBackgroundClick?.(ev)
      } else {
        holdSuppressClick()
        if (pan.pointerType === 'touch') {
          if (nowMs() - pan.lastT < 120) startMomentum(pan.velX, pan.velY)
        }
      }
    }
  }

  function abortPointer(ev) {
    if (!pointersRef.current.has(ev.pointerId)) return
    pointersRef.current.clear()
    cancelMomentum()
    clearSuppressClick()
    resetGesture()
  }

  // pointercancel means the browser took the gesture away; drop everything.
  function handlePointerCancel(ev) {
    abortPointer(ev)
  }

  // `lostpointercapture` bubbles. When a touch that started on a card loses its
  // implicit capture as the canvas takes capture at the drag threshold, the
  // event targets the card — that transfer must not cancel our own drag.
  function handleLostPointerCapture(ev) {
    if (ev.target !== ev.currentTarget) return
    abortPointer(ev)
  }

  function handleClickCapture(ev) {
    if (!suppressClickRef.current) return
    // Keyboard activation has no preceding pointerdown and must never be eaten.
    if (ev.detail === 0) return
    if (ev.target?.closest?.(CONTROL_SELECTOR)) return
    clearSuppressClick()
    ev.stopPropagation()
    ev.preventDefault()
  }

  function handleWheel(ev) {
    cancelMomentum()
    if (!ev.ctrlKey && !ev.metaKey) return
    ev.preventDefault()
    const rect = vpRef.current?.getBoundingClientRect()
    const ox = rect ? ev.clientX - rect.left : roomRef.current.width / 2
    const oy = rect ? ev.clientY - rect.top : roomRef.current.height / 2
    const factor = Math.exp(-ev.deltaY * 0.0025)
    userAdjustedRef.current = true
    const prev = viewRef.current
    const nextK = clamp(prev.k * factor, MIN_ZOOM, MAX_ZOOM)
    const ratio = nextK / prev.k
    commitView({
      k: nextK,
      x: Math.round(ox - (ox - prev.x) * ratio),
      y: Math.round(oy - (oy - prev.y) * ratio),
    })
  }

  const worldWidth = Math.max(layout?.width || 640, 320)
  const worldHeight = Math.max(layout?.height || 420, 260)
  moveHandlerRef.current = applyPointerMove

  return (
    <div
      ref={vpRef}
      className={`sm-canvas ${dragging ? 'is-dragging' : ''} ${pickMode?.active ? 'is-picking' : ''}`}
      role="region"
      aria-label={ariaLabel}
      onPointerDown={handlePointerDown}
      onPointerMove={handlePointerMove}
      onPointerUp={handlePointerUp}
      onPointerCancel={handlePointerCancel}
      onLostPointerCapture={handleLostPointerCapture}
      onClickCapture={handleClickCapture}
      onWheel={handleWheel}
    >
      {pickMode?.active && (
        <div className="sm-pick-bar" role="status">
          <span>
            Click a highlighted card on the map to connect with{' '}
            <strong>{pickMode.sourceTitle || 'selected item'}</strong>
          </span>
          <button
            type="button"
            className="sm-chip-btn"
            onClick={(ev) => {
              ev.stopPropagation()
              pickMode.onCancel?.()
            }}
          >
            Cancel
          </button>
        </div>
      )}

      <div
        className="sm-world"
        style={{
          width: `${worldWidth}px`,
          height: `${worldHeight}px`,
          transform: `translate(${view.x}px, ${view.y}px) scale(${view.k})`,
        }}
      >
        <SpatialEdges
          overlay={true}
          edges={layout?.edges || []}
          mitigations={layout?.mitigations || []}
          width={worldWidth}
          height={worldHeight}
          canWrite={canWrite}
          focusLineage={focusLineage}
          selectedEdgeId={selectedEdgeId}
          compactPills={compactPills}
          onSelectEdge={onSelectEdge}
          onMitigateEdge={onMitigateEdge}
        />
        <div className="sm-nodes-layer">{children}</div>
      </div>

      <div className="sm-zoombar" role="group" aria-label="Canvas zoom controls">
        <button
          type="button"
          className="sm-zoom-btn"
          aria-label="Zoom out canvas"
          title="Zoom out"
          onClick={(ev) => {
            ev.stopPropagation()
            adjustZoom(1 / 1.18)
          }}
        >
          −
        </button>
        <button
          type="button"
          className="sm-zoom-pct"
          aria-label="Reset canvas zoom to 100%"
          title="Reset to 100%"
          onClick={(ev) => {
            ev.stopPropagation()
            cancelMomentum()
            userAdjustedRef.current = true
            commitView({ ...viewRef.current, k: 1 })
          }}
        >
          {Math.round(view.k * 100)}%
        </button>
        <button
          type="button"
          className="sm-zoom-btn"
          aria-label="Zoom in canvas"
          title="Zoom in"
          onClick={(ev) => {
            ev.stopPropagation()
            adjustZoom(1.18)
          }}
        >
          +
        </button>
        <button
          type="button"
          className="sm-zoom-btn sm-zoom-fit"
          aria-label="Fit map to view"
          title="Fit graph into view"
          onClick={(ev) => {
            ev.stopPropagation()
            fitToView()
          }}
        >
          Fit
        </button>
      </div>
    </div>
  )
}
