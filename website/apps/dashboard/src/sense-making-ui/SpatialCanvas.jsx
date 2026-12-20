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
  const dragRef = useRef(null)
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

  const fitToView = useCallback(() => {
    const r = roomRef.current
    userAdjustedRef.current = false
    setView(
      computeInitialViewport({
        layout,
        roomWidth: r.width,
        roomHeight: r.height,
        readableZoom: minInitialZoom,
      }),
    )
  }, [layout, minInitialZoom])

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
      setView(
        computeInitialViewport({
          layout,
          roomWidth: room.width,
          roomHeight: room.height,
          readableZoom: minInitialZoom,
        }),
      )
    }
  }, [focalKey, room.width, room.height, layout, minInitialZoom])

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

  function adjustZoom(factor) {
    userAdjustedRef.current = true
    setView((prev) => {
      const nextK = clamp(Math.round(prev.k * factor * 100) / 100, MIN_ZOOM, MAX_ZOOM)
      const ratio = nextK / prev.k
      const cx = roomRef.current.width / 2
      const cy = roomRef.current.height / 2
      return {
        k: nextK,
        x: Math.round(cx - (cx - prev.x) * ratio),
        y: Math.round(cy - (cy - prev.y) * ratio),
      }
    })
  }

  function handlePointerDown(ev) {
    if (ev.button !== 0) return
    if (ev.target.closest('.sm-node, .sm-edge-pill, .sm-stub, .sm-zoombar, .sm-pick-bar, button, input, select')) {
      return
    }
    dragRef.current = {
      id: ev.pointerId,
      sx: ev.clientX,
      sy: ev.clientY,
      vx: view.x,
      vy: view.y,
      moved: false,
    }
    setDragging(true)
    try {
      ev.currentTarget.setPointerCapture?.(ev.pointerId)
    } catch {
      // Ignore synthetic events in tests
    }
  }

  function handlePointerMove(ev) {
    const d = dragRef.current
    if (!d) return
    const dx = ev.clientX - d.sx
    const dy = ev.clientY - d.sy
    if (Math.hypot(dx, dy) > 3) d.moved = true
    if (d.moved) {
      userAdjustedRef.current = true
      setView((prev) => ({ ...prev, x: Math.round(d.vx + dx), y: Math.round(d.vy + dy) }))
    }
  }

  function handlePointerUp(ev) {
    const d = dragRef.current
    if (!d) return
    dragRef.current = null
    setDragging(false)
    if (!d.moved) {
      onBackgroundClick?.(ev)
    }
  }

  function handleWheel(ev) {
    if (!ev.ctrlKey && !ev.metaKey) return
    ev.preventDefault()
    const rect = vpRef.current?.getBoundingClientRect()
    const ox = rect ? ev.clientX - rect.left : roomRef.current.width / 2
    const oy = rect ? ev.clientY - rect.top : roomRef.current.height / 2
    const factor = Math.exp(-ev.deltaY * 0.0025)
    userAdjustedRef.current = true
    setView((prev) => {
      const nextK = clamp(prev.k * factor, MIN_ZOOM, MAX_ZOOM)
      const ratio = nextK / prev.k
      return {
        k: nextK,
        x: Math.round(ox - (ox - prev.x) * ratio),
        y: Math.round(oy - (oy - prev.y) * ratio),
      }
    })
  }

  const worldWidth = Math.max(layout?.width || 640, 320)
  const worldHeight = Math.max(layout?.height || 420, 260)

  return (
    <div
      ref={vpRef}
      className={`sm-canvas ${dragging ? 'is-dragging' : ''} ${pickMode?.active ? 'is-picking' : ''}`}
      role="region"
      aria-label={ariaLabel}
      onPointerDown={handlePointerDown}
      onPointerMove={handlePointerMove}
      onPointerUp={handlePointerUp}
      onPointerCancel={() => { dragRef.current = null; setDragging(false) }}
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
            userAdjustedRef.current = true
            setView((prev) => ({ ...prev, k: 1 }))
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
