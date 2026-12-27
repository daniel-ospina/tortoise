// Adapted from XMihura/Kanvas (MIT license): layered slot routing, crossing
// minimization (barycenter + transposition), Brandes-Köpf-style median chain
// alignment, transitive implied-edge hiding, completed-leaf folding, readable
// viewport framing, and headless layout clutter metrics.

export const READABLE_ZOOM = 0.7
export const MIN_ZOOM = 0.25
export const MAX_ZOOM = 2.0

const ARROW_GAP = 7
const PAD = 40
const GAP_X = 24
const SLOT_W = 14
const SLOT_GAP = 10

const CASCADE_GEO = {
  ROOT_W: 296,
  NODE_W: 226,
  RELATED_W: 204,
  STUB_W: 226,
  STUB_H: 44,
  LEVEL_GAP: 84,
}

const DECISION_GEO = {
  DEC_W: 344,
  OPT_W: 280,
  CLAIM_W: 220,
  MIT_W: 204,
  LEVEL_GAP: 88,
}

const CHILD_TO_PARENT_PREDS = new Set([
  'addresses',
  'serves',
  'realises',
  'supports',
  'refutes',
  'IMPL',
  'Impl',
  'NAND',
  'Nand',
  'coherence',
  'consideredIn',
  'selectedIn',
])

const COMPLETED_STATUSES = new Set(['delivered', 'done', 'completed'])

export function clamp(v, lo, hi) {
  return Math.max(lo, Math.min(hi, v))
}

function edgeKeyOf(edge, idx = 0) {
  return String(edge?.id || edge?.operator_id || `${edge?.from_id || ''}:${edge?.predicate || ''}:${edge?.to_id || ''}:${idx}`)
}

function isCompletedNode(node) {
  if (!node) return false
  if (node.goal_state === 'achieved') return true
  const st = String(node.status || '').toLowerCase()
  const badge = String(node.lifecycle_badge || '').toLowerCase()
  return COMPLETED_STATUSES.has(st) || COMPLETED_STATUSES.has(badge)
}

function estimateTitleLines(title, charsPerLine) {
  const len = String(title || '').trim().length
  return clamp(Math.ceil(len / charsPerLine), 1, 3)
}

function cascadeNodeSize(node, { isRoot = false, isRelated = false, zoomMode = 'Balanced', indicators = [], targets = [] } = {}) {
  if (isRoot) {
    const titleLines = estimateTitleLines(node?.title, 26)
    const indCount = zoomMode === 'Overview'
      ? 0
      : zoomMode === 'Detailed'
        ? Math.min(indicators.length, 4)
        : Math.min(indicators.length, 2)
    const targetCount = zoomMode === 'Overview' ? 0 : Math.min((targets || []).length, 2)
    const perInd = zoomMode === 'Detailed' ? 50 : 40
    const base = zoomMode === 'Overview' ? 104 : 118
    return {
      w: CASCADE_GEO.ROOT_W,
      h: base + titleLines * 20 + indCount * perInd + targetCount * 34,
    }
  }
  if (isRelated) {
    const lines = estimateTitleLines(node?.title, 22)
    return {
      w: CASCADE_GEO.RELATED_W,
      h: 76 + lines * 18,
    }
  }
  const lines = estimateTitleLines(node?.title, 23)
  const extraDetail = zoomMode === 'Detailed' ? 18 : 0
  const base = zoomMode === 'Overview' ? 68 : 88
  return {
    w: CASCADE_GEO.NODE_W,
    h: base + lines * 18 + extraDetail,
  }
}

function decisionNodeSize(node, role) {
  const lines = estimateTitleLines(node?.title || node?.content || node?.reason, role === 'decision' ? 32 : 24)
  if (role === 'decision') {
    return { w: DECISION_GEO.DEC_W, h: 78 + lines * 20 + (node?.description ? 32 : 0) }
  }
  if (role === 'option') {
    return { w: DECISION_GEO.OPT_W, h: 112 + lines * 19 }
  }
  if (role === 'mitigation') {
    const mLines = estimateTitleLines(node?.reason || node?.content || node?.title, 24)
    return { w: DECISION_GEO.MIT_W, h: 66 + mLines * 17 }
  }
  return { w: DECISION_GEO.CLAIM_W, h: 76 + lines * 18 }
}

/**
 * Classify directed edges so cycle edges and self-loops are marked `isBackEdge`
 * without mutating the caller's edge objects.
 */
export function breakCycles(rootIds, nodeIds, directedEdges) {
  const idSet = new Set(nodeIds)
  const adj = new Map()
  for (const id of idSet) adj.set(id, [])
  directedEdges.forEach((e, idx) => {
    const u = e.flowFrom ?? e.from_id
    const v = e.flowTo ?? e.to_id
    if (idSet.has(u) && idSet.has(v)) {
      adj.get(u).push({ v, idx })
    }
  })

  const state = new Map() // 0 = unvisited, 1 = visiting, 2 = done
  const backIndices = new Set()

  function dfsStart(start) {
    if (state.get(start)) return
    const stack = [{ node: start, i: 0 }]
    state.set(start, 1)
    while (stack.length) {
      const top = stack[stack.length - 1]
      const list = adj.get(top.node) || []
      if (top.i < list.length) {
        const { v, idx } = list[top.i++]
        if (v === top.node) {
          backIndices.add(idx)
          continue
        }
        const st = state.get(v) || 0
        if (st === 1) {
          backIndices.add(idx)
        } else if (st === 0) {
          state.set(v, 1)
          stack.push({ node: v, i: 0 })
        }
      } else {
        state.set(top.node, 2)
        stack.pop()
      }
    }
  }

  for (const r of rootIds) {
    if (idSet.has(r)) dfsStart(r)
  }
  for (const id of idSet) dfsStart(id)

  return directedEdges.map((e, idx) => ({
    ...e,
    isBackEdge: Boolean(e.isBackEdge || backIndices.has(idx) || (e.flowFrom ?? e.from_id) === (e.flowTo ?? e.to_id)),
  }))
}

/**
 * Hide redundant transitive edge A -> C when another path A -> ... -> C of length >= 2 exists.
 * Never marks mitigated edges, NAND/refutation edges, Related edges, or direct unverified links
 * as implied so epistemic tensions never vanish silently.
 */
export function computeTransitiveImplied(nodeIds, edges) {
  const idSet = new Set(nodeIds)
  const depsOf = new Map()
  for (const id of idSet) depsOf.set(id, [])

  const candidates = []
  for (const e of edges) {
    if (e.isBackEdge) continue
    const from = e.flowFrom ?? e.from_id
    const to = e.flowTo ?? e.to_id
    if (!idSet.has(from) || !idSet.has(to) || from === to) continue
    const list = depsOf.get(to)
    if (!list.includes(from)) list.push(from)
    candidates.push({ e, from, to })
  }

  const memo = new Map()
  function ancestorsOf(k) {
    if (memo.has(k)) return memo.get(k)
    const seen = new Set()
    const stack = [...(depsOf.get(k) || [])]
    while (stack.length) {
      const x = stack.pop()
      if (seen.has(x)) continue
      seen.add(x)
      for (const prev of depsOf.get(x) || []) stack.push(prev)
    }
    memo.set(k, seen)
    return seen
  }

  const implied = new Set()
  for (const { e, from, to } of candidates) {
    if (e.isRelated || e.predicate === 'related') continue
    if (e.mechanism === 'NAND' || e.predicate === 'refutes') continue
    if (e.edge_kind === 'direct') continue
    if (Array.isArray(e.mitigations) && e.mitigations.length > 0) continue

    const parents = depsOf.get(to) || []
    if (parents.some((other) => other !== from && ancestorsOf(other).has(from))) {
      implied.add(e._key || edgeKeyOf(e))
    }
  }
  return implied
}

/**
 * Fold >= `minFold` completed leaf items sharing the same parent into a compact stub card.
 */
export function foldCompletedNodes(
  rootId,
  nodes,
  edges,
  { expandedGroups = new Set(), keepId = null, minFold = 3 } = {},
) {
  const nodeMap = new Map(nodes.map((n) => [n.id, n]))
  const childMap = new Map()
  const parentMap = new Map()

  for (const e of edges) {
    const a = e.from_id
    const b = e.to_id
    if (!nodeMap.has(a) && a !== rootId) continue
    if (!nodeMap.has(b) && b !== rootId) continue
    const reverse = CHILD_TO_PARENT_PREDS.has(e.predicate) || CHILD_TO_PARENT_PREDS.has(e.mechanism)
    const parent = b === rootId ? rootId : a === rootId ? rootId : (reverse ? b : a)
    const child = parent === a ? b : a
    if (child === rootId || parent === child) continue
    if (!childMap.has(parent)) childMap.set(parent, [])
    if (!childMap.get(parent).includes(child)) childMap.get(parent).push(child)
    if (!parentMap.has(child)) parentMap.set(child, parent)
  }

  const doneByParent = new Map()
  for (const n of nodes) {
    if (n.id === rootId) continue
    if (!isCompletedNode(n)) continue
    const kids = (childMap.get(n.id) || []).filter((cid) => nodeMap.has(cid))
    if (kids.length > 0) continue
    const pid = parentMap.get(n.id) || rootId
    if (!doneByParent.has(pid)) doneByParent.set(pid, [])
    doneByParent.get(pid).push(n.id)
  }

  const stubs = []
  const foldedSet = new Set()
  for (const [parentId, ids] of doneByParent) {
    if (ids.length < minFold) continue
    const isOpen = expandedGroups.has(parentId)
    const foldedIds = isOpen ? [] : ids.filter((id) => id !== keepId)
    for (const id of foldedIds) foldedSet.add(id)
    stubs.push({
      id: `stub:${parentId}`,
      isStub: true,
      parentId,
      count: ids.length,
      ids,
      foldedIds,
      open: isOpen,
      label: isOpen ? `✓ ${ids.length} delivered · Fold` : `✓ ${ids.length} delivered · Show`,
    })
  }

  return {
    nodes: nodes.filter((n) => !foldedSet.has(n.id)),
    stubs,
    foldedIds: foldedSet,
  }
}

export function cubicPointAt(t, p0, c1, c2, p3) {
  const u = 1 - t
  const a = u * u * u
  const b = 3 * u * u * t
  const c = 3 * u * t * t
  const d = t * t * t
  return {
    x: a * p0.x + b * c1.x + c * c2.x + d * p3.x,
    y: a * p0.y + b * c1.y + c * c2.y + d * p3.y,
  }
}

export function segmentsToPathD(segs) {
  if (!segs || segs.length === 0) return ''
  let d = `M ${segs[0][0].x.toFixed(1)} ${segs[0][0].y.toFixed(1)}`
  for (const [, c1, c2, q] of segs) {
    d += ` C ${c1.x.toFixed(1)} ${c1.y.toFixed(1)}, ${c2.x.toFixed(1)} ${c2.y.toFixed(1)}, ${q.x.toFixed(1)} ${q.y.toFixed(1)}`
  }
  return d
}

function verticalCurve(a, b, bend = 34, endGapY = 0) {
  const dy = b.y - a.y
  const dir = dy >= 0 ? 1 : -1
  const dist = Math.max(bend, Math.abs(dy) * 0.5)
  const endY = b.y - dir * endGapY
  return [
    a,
    { x: a.x, y: a.y + dir * dist },
    { x: b.x, y: endY - dir * dist },
    { x: b.x, y: endY },
  ]
}

function lineSegment(a, b) {
  return [
    a,
    { x: a.x + (b.x - a.x) / 3, y: a.y + (b.y - a.y) / 3 },
    { x: a.x + ((b.x - a.x) * 2) / 3, y: a.y + ((b.y - a.y) * 2) / 3 },
    b,
  ]
}

export function computePillPoint(segs, tOverride = null) {
  if (!segs || segs.length === 0) return { x: 0, y: 0 }
  const midIdx = Math.floor(segs.length / 2)
  const [p0, c1, c2, p3] = segs[midIdx]
  const t = tOverride !== null ? tOverride : (segs.length === 1 ? 0.48 : 0.5)
  return cubicPointAt(t, p0, c1, c2, p3)
}

function deoverlapPills(edges, placedBoxes = []) {
  const visible = edges.filter((e) => !e.implied && Array.isArray(e.segs) && e.segs.length > 0)
  const candidatesT = [0.48, 0.34, 0.62, 0.25, 0.72]
  const placedPills = []

  const hitsBox = (x, y) =>
    placedBoxes.some(
      (b) => x > b.x - 42 && x < b.x + b.w + 42 && y > b.y - 12 && y < b.y + b.h + 12,
    )
  const hitsPill = (x, y) =>
    placedPills.some((p) => Math.abs(x - p.x) < 104 && Math.abs(y - p.y) < 25)

  for (const edge of visible) {
    let chosen = computePillPoint(edge.segs)
    if (hitsPill(chosen.x, chosen.y) || hitsBox(chosen.x, chosen.y)) {
      let found = null
      for (const t of candidatesT) {
        const pt = computePillPoint(edge.segs, t)
        if (!hitsPill(pt.x, pt.y) && !hitsBox(pt.x, pt.y)) {
          found = pt
          break
        }
      }
      if (!found) {
        for (const shift of [26, -26, 48, -48]) {
          const pt = { x: chosen.x, y: chosen.y + shift }
          if (!hitsPill(pt.x, pt.y)) {
            found = pt
            break
          }
        }
      }
      if (found) chosen = found
    }
    edge.pillX = Math.round(chosen.x * 10) / 10
    edge.pillY = Math.round(chosen.y * 10) / 10
    placedPills.push({ x: edge.pillX, y: edge.pillY })
  }
}

/**
 * Core layered Kanvas-style DAG layout + slot router (top-down flow along Y, lanes along X).
 * Preserves semantic edge direction (`from_id -> to_id`) for arrow markers while routing
 * intermediate segments top-down through dedicated gap slots so arrows never cross behind cards.
 */
function routeLayeredGraph({ items, edges, fixedTierOrder = null, levelGap = 86 }) {
  if (items.length === 0) {
    return { placedItems: new Map(), routedEdges: [], width: PAD * 2, height: PAD * 2 }
  }

  const itemMap = new Map(items.map((it) => [it.id, it]))
  const tierMap = new Map()
  let maxTier = 0
  for (const it of items) {
    const t = Math.max(0, Number(it.tier) || 0)
    tierMap.set(it.id, t)
    if (t > maxTier) maxTier = t
  }

  // Classify edges into flow-downward, same-tier, back, and implied.
  const prepared = edges.map((e, idx) => ({
    ...e,
    _key: edgeKeyOf(e, idx),
    flowFrom: tierMap.get(e.from_id) <= tierMap.get(e.to_id) ? e.from_id : e.to_id,
    flowTo: tierMap.get(e.from_id) <= tierMap.get(e.to_id) ? e.to_id : e.from_id,
  }))

  const sameTierOrBack = []
  const hierarchical = []
  for (const e of prepared) {
    if (!itemMap.has(e.from_id) || !itemMap.has(e.to_id)) continue
    if (e.isBackEdge || e.from_id === e.to_id) {
      sameTierOrBack.push({ ...e, isBackEdge: true })
      continue
    }
    const ta = tierMap.get(e.flowFrom)
    const tb = tierMap.get(e.flowTo)
    if (ta === tb) {
      sameTierOrBack.push({ ...e, sameTier: true })
    } else {
      hierarchical.push(e)
    }
  }

  const impliedSet = computeTransitiveImplied(items.map((i) => i.id), hierarchical)

  // Node/slot structures per tier (X-axis ordering & alignment)
  const nodesByTier = Array.from({ length: maxTier + 1 }, () => [])
  const widthOf = new Map()
  const heightOf = new Map()
  const up = new Map()
  const down = new Map()

  const registerLayoutNode = (id, t, w, h) => {
    widthOf.set(id, w)
    heightOf.set(id, h)
    tierMap.set(id, t)
    up.set(id, [])
    down.set(id, [])
    nodesByTier[t].push(id)
  }

  for (const it of items) {
    registerLayoutNode(it.id, tierMap.get(it.id), it.w, it.h)
  }

  // Respect fixed tier ordering hints (e.g. Support left, Refute right; Related at end of Tier 1)
  if (fixedTierOrder) {
    for (let t = 0; t <= maxTier; t++) {
      const orderFn = fixedTierOrder(t)
      if (orderFn) nodesByTier[t].sort(orderFn)
    }
  }

  const drawnChains = []
  for (const e of hierarchical) {
    if (impliedSet.has(e._key)) continue
    const tA = tierMap.get(e.flowFrom)
    const tB = tierMap.get(e.flowTo)
    const via = []
    for (let t = tA + 1; t < tB; t++) {
      const slotId = `slot:${e._key}@${t}`
      registerLayoutNode(slotId, t, SLOT_W, 0)
      via.push(slotId)
    }
    const chainNodes = [e.flowFrom, ...via, e.flowTo]
    for (let i = 1; i < chainNodes.length; i++) {
      down.get(chainNodes[i - 1]).push(chainNodes[i])
      up.get(chainNodes[i]).push(chainNodes[i - 1])
    }
    drawnChains.push({ edge: e, flowFrom: e.flowFrom, flowTo: e.flowTo, via })
  }

  // Compute tier Y positions from actual max card height per tier
  const tierTop = []
  const tierHeight = []
  let curY = PAD
  for (let t = 0; t <= maxTier; t++) {
    let mh = 0
    for (const id of nodesByTier[t]) mh = Math.max(mh, heightOf.get(id) || 0)
    if (mh === 0) mh = 80
    tierTop.push(curY)
    tierHeight.push(mh)
    curY += mh + levelGap
  }

  const gapBetween = (a, b) =>
    widthOf.get(a) === SLOT_W || widthOf.get(b) === SLOT_W ? SLOT_GAP : GAP_X

  const center = new Map()
  const leftPos = new Map()

  const packSimple = () => {
    let widest = 0
    const rowWidths = []
    for (let t = 0; t <= maxTier; t++) {
      const ids = nodesByTier[t]
      let x = 0
      ids.forEach((id, i) => {
        if (i) x += gapBetween(ids[i - 1], id)
        leftPos.set(id, x)
        x += widthOf.get(id)
      })
      rowWidths.push(x)
      widest = Math.max(widest, x)
    }
    for (let t = 0; t <= maxTier; t++) {
      const shift = PAD + (widest - rowWidths[t]) / 2
      for (const id of nodesByTier[t]) {
        const lx = leftPos.get(id) + shift
        leftPos.set(id, lx)
        center.set(id, lx + widthOf.get(id) / 2)
      }
    }
  }
  packSimple()

  // Barycenter sweeps + transposition (Kanvas crossing minimization, skipped when tier is pinned)
  const rank = new Map()
  const refreshRank = () => {
    for (let t = 0; t <= maxTier; t++) {
      nodesByTier[t].forEach((id, i) => rank.set(id, i))
    }
  }
  const inversions = (arr) => {
    let inv = 0
    for (let i = 0; i < arr.length; i++) {
      for (let j = i + 1; j < arr.length; j++) {
        if (arr[i] > arr[j]) inv++
      }
    }
    return inv
  }
  const totalCrossings = () => {
    refreshRank()
    let c = 0
    for (let t = 0; t < maxTier; t++) {
      const segs = []
      for (const u of nodesByTier[t]) {
        for (const v of down.get(u) || []) segs.push([rank.get(u), rank.get(v)])
      }
      segs.sort((a, b) => a[0] - b[0] || a[1] - b[1])
      c += inversions(segs.map((s) => s[1]))
    }
    return c
  }

  const bary = (id, nbrs) =>
    nbrs.length
      ? nbrs.reduce((s, n) => s + (center.get(n) ?? 0), 0) / nbrs.length
      : (center.get(id) ?? 0)

  const tierPinKey = (id, t) => (fixedTierOrder && !String(id).startsWith('slot:') ? t : null)
  let bestSnap = nodesByTier.map((row) => [...row])
  let bestCross = totalCrossings()

  for (let pass = 0; pass < 8 && bestCross > 0; pass++) {
    const forward = pass % 2 === 0
    for (let i = 0; i <= maxTier; i++) {
      const t = forward ? i : maxTier - i
      const ids = nodesByTier[t]
      if (ids.length < 2) continue
      const scores = new Map(ids.map((id) => [id, bary(id, forward ? up.get(id) : down.get(id))]))
      if (fixedTierOrder && fixedTierOrder(t)) {
        // Keep card polarity groups intact; move slots freely around cards
        const orderHint = fixedTierOrder(t)
        ids.sort((a, b) => {
          const sa = String(a).startsWith('slot:')
          const sb = String(b).startsWith('slot:')
          if (!sa && !sb) {
            const cmp = orderHint(a, b)
            if (cmp !== 0) return cmp
          }
          return scores.get(a) - scores.get(b)
        })
      } else {
        ids.sort((a, b) => scores.get(a) - scores.get(b))
      }
      packSimple()
    }
    const c = totalCrossings()
    if (c < bestCross) {
      bestCross = c
      bestSnap = nodesByTier.map((row) => [...row])
    }
  }
  bestSnap.forEach((row, t) => {
    nodesByTier[t] = row
  })
  packSimple()
  refreshRank()

  // Adjacent transposition within non-pinned pairs or slots
  const pairCross = (u, v, sideMap) => {
    let c = 0
    for (const a of sideMap.get(u) || []) {
      for (const b of sideMap.get(v) || []) if (rank.get(a) > rank.get(b)) c++
    }
    return c
  }
  for (let round = 0, improved = true; improved && round < 8; round++) {
    improved = false
    for (let t = 0; t <= maxTier; t++) {
      const ids = nodesByTier[t]
      const hint = fixedTierOrder ? fixedTierOrder(t) : null
      for (let i = 0; i + 1 < ids.length; i++) {
        const u = ids[i]
        const v = ids[i + 1]
        if (hint && !String(u).startsWith('slot:') && !String(v).startsWith('slot:')) {
          if (hint(u, v) !== 0) continue
        }
        const before = pairCross(u, v, up) + pairCross(u, v, down)
        const after = pairCross(v, u, up) + pairCross(v, u, down)
        if (after < before) {
          ids[i] = v
          ids[i + 1] = u
          refreshRank()
          improved = true
        }
      }
    }
  }
  void tierPinKey

  // Port spreading along top/bottom of each card so arrowheads fan cleanly
  const outOff = new Map()
  const inOff = new Map()
  const spreadPorts = (id, nbrs) => {
    const w = widthOf.get(id) || SLOT_W
    if (w === SLOT_W || nbrs.length <= 1) return new Map(nbrs.map((n) => [n, 0]))
    const maxSpan = Math.max(0, w - 36)
    const step = Math.min(26, maxSpan / Math.max(1, nbrs.length - 1))
    const ordered = [...nbrs].sort((a, b) => (rank.get(a) ?? 0) - (rank.get(b) ?? 0))
    return new Map(ordered.map((n, idx) => [n, (idx - (ordered.length - 1) / 2) * step]))
  }
  for (const id of widthOf.keys()) {
    outOff.set(id, spreadPorts(id, down.get(id) || []))
    inOff.set(id, spreadPorts(id, up.get(id) || []))
  }

  // Brandes-Köpf-style median alignment (two-pass pull to parent/child centers + push overlap resolution)
  const alignAlong = (fromTop) => {
    const xPos = new Map(leftPos)
    const tiers = Array.from({ length: maxTier + 1 }, (_, i) => (fromTop ? i : maxTier - i))
    for (const t of tiers) {
      const ids = nodesByTier[t]
      const ideal = new Map()
      for (const id of ids) {
        const nbrs = fromTop ? up.get(id) : down.get(id)
        if (!nbrs || nbrs.length === 0) {
          ideal.set(id, xPos.get(id))
          continue
        }
        const sorted = [...nbrs].sort((a, b) => (xPos.get(a) + widthOf.get(a) / 2) - (xPos.get(b) + widthOf.get(b) / 2))
        const ref = sorted[Math.floor(sorted.length / 2)]
        const refCx = xPos.get(ref) + widthOf.get(ref) / 2
        const offRef = fromTop ? (outOff.get(ref)?.get(id) || 0) : (inOff.get(ref)?.get(id) || 0)
        const offSelf = fromTop ? (inOff.get(id)?.get(ref) || 0) : (outOff.get(id)?.get(ref) || 0)
        ideal.set(id, refCx + offRef - offSelf - widthOf.get(id) / 2)
      }
      // Enforce non-overlapping order while staying centered near ideal positions
      for (let i = 0; i < ids.length; i++) {
        const id = ids[i]
        let lx = ideal.get(id)
        if (i > 0) {
          const prev = ids[i - 1]
          lx = Math.max(lx, xPos.get(prev) + widthOf.get(prev) + gapBetween(prev, id))
        }
        xPos.set(id, lx)
      }
      // Pull earlier nodes backward toward median if slack opened on right
      for (let i = ids.length - 2; i >= 0; i--) {
        const id = ids[i]
        const next = ids[i + 1]
        const maxAllowed = xPos.get(next) - gapBetween(id, next) - widthOf.get(id)
        if (ideal.get(id) > xPos.get(id) && xPos.get(id) < maxAllowed) {
          xPos.set(id, Math.min(ideal.get(id), maxAllowed))
        }
      }
    }
    return xPos
  }

  const downAlign = alignAlong(true)
  const upAlign = alignAlong(false)
  const finalLeft = new Map()
  for (const id of widthOf.keys()) {
    finalLeft.set(id, Math.round(((downAlign.get(id) + upAlign.get(id)) / 2) * 10) / 10)
  }

  // Enforce strict intra-row separation & normalize horizontal origin to PAD
  let minX = Infinity
  let maxX = -Infinity
  for (let t = 0; t <= maxTier; t++) {
    const ids = nodesByTier[t]
    for (let i = 1; i < ids.length; i++) {
      const prev = ids[i - 1]
      const cur = ids[i]
      const minLeft = finalLeft.get(prev) + widthOf.get(prev) + gapBetween(prev, cur)
      if (finalLeft.get(cur) < minLeft) finalLeft.set(cur, minLeft)
    }
    for (const id of ids) {
      minX = Math.min(minX, finalLeft.get(id))
      maxX = Math.max(maxX, finalLeft.get(id) + widthOf.get(id))
    }
  }
  const shiftX = PAD - (Number.isFinite(minX) ? minX : 0)
  for (const id of widthOf.keys()) {
    const lx = Math.round((finalLeft.get(id) + shiftX) * 10) / 10
    finalLeft.set(id, lx)
    center.set(id, lx + widthOf.get(id) / 2)
  }

  const placedItems = new Map()
  for (const it of items) {
    const t = tierMap.get(it.id)
    const x = finalLeft.get(it.id)
    const y = tierTop[t]
    placedItems.set(it.id, { ...it, x, y, cx: x + it.w / 2, bottom: y + it.h })
  }

  // Slot coordinates for skip-level routing
  const slotCenter = new Map()
  for (let t = 0; t <= maxTier; t++) {
    for (const id of nodesByTier[t]) {
      if (String(id).startsWith('slot:')) {
        slotCenter.set(id, {
          x: center.get(id),
          top: tierTop[t],
          bottom: tierTop[t] + tierHeight[t],
        })
      }
    }
  }

  const totalWidth = Math.max(PAD * 2 + 240, maxX - minX + PAD * 2)
  const totalHeight = curY - levelGap + PAD

  // Build cubic Bézier segments preserving TRUE semantic direction (from_id -> to_id)!
  const routedEdges = []
  for (const { edge, flowFrom, flowTo, via } of drawnChains) {
    const semUp = flowFrom !== edge.from_id
    const startId = edge.from_id
    const endId = edge.to_id
    const arrowGapStart = edge.direction === '<->' ? ARROW_GAP : 0
    const arrowGapEnd = ARROW_GAP

    const pFrom = placedItems.get(flowFrom)
    const pTo = placedItems.get(flowTo)
    const firstFlow = via[0] || flowTo
    const lastFlow = via[via.length - 1] || flowFrom

    if (!semUp) {
      // Semantic direction equals top-down flow (from_id is above to_id)
      let prev = {
        x: pFrom.cx + (outOff.get(flowFrom)?.get(firstFlow) || 0),
        y: pFrom.bottom + arrowGapStart,
      }
      const segs = []
      for (const sId of via) {
        const sl = slotCenter.get(sId)
        const entry = { x: sl.x, y: sl.top }
        const exit = { x: sl.x, y: sl.bottom }
        segs.push(verticalCurve(prev, entry, 30, 0), lineSegment(entry, exit))
        prev = exit
      }
      const endPt = {
        x: pTo.cx + (inOff.get(flowTo)?.get(lastFlow) || 0),
        y: pTo.y,
      }
      segs.push(verticalCurve(prev, endPt, 30, arrowGapEnd))
      routedEdges.push({
        ...edge,
        _key: edge._key,
        implied: false,
        segs,
        d: segmentsToPathD(segs),
      })
    } else {
      // Semantic direction goes UP (startId = lower tier -> endId = upper tier)
      const revVia = [...via].reverse()
      let prev = {
        x: pTo.cx + (inOff.get(flowTo)?.get(lastFlow) || 0),
        y: pTo.y - arrowGapStart,
      }
      const segs = []
      for (const sId of revVia) {
        const sl = slotCenter.get(sId)
        const entry = { x: sl.x, y: sl.bottom }
        const exit = { x: sl.x, y: sl.top }
        segs.push(verticalCurve(prev, entry, 30, 0), lineSegment(entry, exit))
        prev = exit
      }
      const endPt = {
        x: pFrom.cx + (outOff.get(flowFrom)?.get(firstFlow) || 0),
        y: pFrom.bottom,
      }
      segs.push(verticalCurve(prev, endPt, 30, arrowGapEnd))
      void startId
      void endId
      routedEdges.push({
        ...edge,
        _key: edge._key,
        implied: false,
        segs,
        d: segmentsToPathD(segs),
      })
    }
  }

  // Implied (hidden-until-focused) edges
  for (const e of hierarchical) {
    if (!impliedSet.has(e._key)) continue
    const a = placedItems.get(e.from_id)
    const b = placedItems.get(e.to_id)
    if (!a || !b) continue
    const goesDown = tierMap.get(e.from_id) < tierMap.get(e.to_id)
    const pStart = { x: a.cx, y: goesDown ? a.bottom : a.y }
    const pEnd = { x: b.cx, y: goesDown ? b.y : b.bottom }
    const segs = [verticalCurve(pStart, pEnd, 36, ARROW_GAP)]
    routedEdges.push({
      ...e,
      _key: e._key,
      implied: true,
      segs,
      d: segmentsToPathD(segs),
      pillX: Math.round(((pStart.x + pEnd.x) / 2) * 10) / 10,
      pillY: Math.round(((pStart.y + pEnd.y) / 2) * 10) / 10,
    })
  }

  // Same-tier or cycle back-edges routed cleanly outside cards so behind === 0
  sameTierOrBack.forEach((e, idx) => {
    const a = placedItems.get(e.from_id)
    const b = placedItems.get(e.to_id)
    if (!a || !b) return
    if (e.from_id === e.to_id) {
      const x = a.x + a.w
      const y1 = a.y + a.h * 0.3
      const y2 = a.y + a.h * 0.7
      const segs = [[
        { x, y: y1 },
        { x: x + 46, y: y1 - 14 },
        { x: x + 46, y: y2 + 14 },
        { x: x + ARROW_GAP, y: y2 },
      ]]
      routedEdges.push({ ...e, _key: e._key, implied: false, segs, d: segmentsToPathD(segs) })
      return
    }
    const ta = tierMap.get(e.from_id)
    const tb = tierMap.get(e.to_id)
    if (ta === tb) {
      const idxA = nodesByTier[ta].indexOf(e.from_id)
      const idxB = nodesByTier[ta].indexOf(e.to_id)
      if (Math.abs(idxA - idxB) === 1) {
        const leftRight = a.x < b.x
        const pStart = { x: leftRight ? a.x + a.w : a.x, y: a.y + a.h * 0.5 }
        const pEnd = { x: leftRight ? b.x - ARROW_GAP : b.x + b.w + ARROW_GAP, y: b.y + b.h * 0.5 }
        const midX = (pStart.x + pEnd.x) / 2
        const segs = [[pStart, { x: midX, y: pStart.y }, { x: midX, y: pEnd.y }, pEnd]]
        routedEdges.push({ ...e, _key: e._key, implied: false, segs, d: segmentsToPathD(segs) })
        return
      }
      // Arc below the row smoothly so it clears every card in the tier
      const dip = a.y + Math.max(a.h, b.h) + 36 + idx * 14
      const pStart = { x: a.cx, y: a.bottom }
      const pEnd = { x: b.cx, y: b.bottom + ARROW_GAP }
      const segs = [[pStart, { x: a.cx, y: dip }, { x: b.cx, y: dip }, pEnd]]
      routedEdges.push({ ...e, _key: e._key, implied: false, segs, d: segmentsToPathD(segs) })
      return
    }
    // Cycle back-edge between different tiers: route along outer right margin
    const laneX = totalWidth - PAD + 18 + idx * 18
    const pStart = { x: a.x + a.w, y: a.y + a.h * 0.5 }
    const pEnd = { x: b.x + b.w + ARROW_GAP, y: b.y + b.h * 0.5 }
    const segs = [[pStart, { x: laneX, y: pStart.y }, { x: laneX, y: pEnd.y }, pEnd]]
    routedEdges.push({ ...e, _key: e._key, implied: false, segs, d: segmentsToPathD(segs) })
  })

  deoverlapPills(routedEdges, [...placedItems.values()])

  // Expand width if outer cycle arcs extended right margin
  let maxRightEdge = totalWidth
  for (const e of routedEdges) {
    for (const seg of e.segs || []) {
      for (const pt of seg) maxRightEdge = Math.max(maxRightEdge, pt.x + PAD)
    }
  }

  return {
    placedItems,
    routedEdges,
    width: Math.ceil(maxRightEdge),
    height: Math.ceil(totalHeight),
  }
}

/**
 * Spatial layout for GoalCascadeMap.
 */
export function layoutGoalCascade({
  root,
  nodes = [],
  edges = [],
  relatedNeighbors = [],
  showRelated = false,
  collapsedIds = new Set(),
  expandedFoldGroups = new Set(),
  keepId = null,
  zoomMode = 'Balanced',
  indicators = [],
  targets = [],
} = {}) {
  if (!root || !root.id) {
    return { nodes: [], stubs: [], mitigations: [], edges: [], width: 320, height: 200, focalIds: [] }
  }

  // Collapse subtrees manually hidden by user (computing descendant counts for badges)
  const rawNodeMap = new Map(nodes.map((n) => [n.id, n]))
  const childrenByParent = new Map()
  for (const e of edges) {
    const rev = CHILD_TO_PARENT_PREDS.has(e.predicate) || CHILD_TO_PARENT_PREDS.has(e.mechanism)
    const p = e.to_id === root.id ? root.id : e.from_id === root.id ? root.id : (rev ? e.to_id : e.from_id)
    const c = p === e.from_id ? e.to_id : e.from_id
    if (c === root.id || p === c) continue
    if (!childrenByParent.has(p)) childrenByParent.set(p, [])
    if (!childrenByParent.get(p).includes(c)) childrenByParent.get(p).push(c)
  }

  const hiddenByCollapse = new Set()
  const hiddenCountOf = new Map()
  for (const cid of collapsedIds) {
    if (!rawNodeMap.has(cid)) continue
    let count = 0
    const stack = [...(childrenByParent.get(cid) || [])]
    const seen = new Set()
    while (stack.length) {
      const k = stack.pop()
      if (seen.has(k) || k === root.id || !rawNodeMap.has(k)) continue
      seen.add(k)
      hiddenByCollapse.add(k)
      count++
      for (const nxt of childrenByParent.get(k) || []) stack.push(nxt)
    }
    hiddenCountOf.set(cid, count)
  }

  const uncollapsedNodes = nodes.filter((n) => !hiddenByCollapse.has(n.id))
  const visibleEdgesBase = edges.filter(
    (e) => !hiddenByCollapse.has(e.from_id) && !hiddenByCollapse.has(e.to_id),
  )

  const folded = foldCompletedNodes(root.id, uncollapsedNodes, visibleEdgesBase, {
    expandedGroups: expandedFoldGroups,
    keepId,
    minFold: 3,
  })
  const visibleNodes = folded.nodes
  const visibleEdges = visibleEdgesBase.filter(
    (e) => !folded.foldedIds.has(e.from_id) && !folded.foldedIds.has(e.to_id),
  )

  // Compute root-anchored hierarchy tiers (root = 0)
  const visSet = new Set([root.id, ...visibleNodes.map((n) => n.id)])
  const undir = new Map()
  for (const id of visSet) undir.set(id, [])
  for (const e of visibleEdges) {
    if (!visSet.has(e.from_id) || !visSet.has(e.to_id)) continue
    undir.get(e.from_id).push(e.to_id)
    undir.get(e.to_id).push(e.from_id)
  }

  const bfsDist = new Map([[root.id, 0]])
  const q = [root.id]
  for (let i = 0; i < q.length; i++) {
    const u = q[i]
    for (const v of undir.get(u) || []) {
      if (!bfsDist.has(v)) {
        bfsDist.set(v, bfsDist.get(u) + 1)
        q.push(v)
      }
    }
  }

  // Orient hierarchical pairs parent -> child to compute longest path depth
  const hierEdges = []
  for (const e of visibleEdges) {
    if (!visSet.has(e.from_id) || !visSet.has(e.to_id) || e.from_id === e.to_id) continue
    const rev = CHILD_TO_PARENT_PREDS.has(e.predicate) || CHILD_TO_PARENT_PREDS.has(e.mechanism)
    let parent = rev ? e.to_id : e.from_id
    let child = rev ? e.from_id : e.to_id
    const da = bfsDist.get(parent) ?? 99
    const db = bfsDist.get(child) ?? 99
    if (da > db) [parent, child] = [child, parent]
    hierEdges.push({ flowFrom: parent, flowTo: child })
  }

  const acyclicHier = breakCycles([root.id], visSet, hierEdges)
  const tierOf = new Map([[root.id, 0]])
  for (const n of visibleNodes) {
    const explicit = Number.isInteger(n.tier) && n.tier >= 1 ? n.tier : (Number.isInteger(n.depth) && n.depth >= 1 ? n.depth : null)
    tierOf.set(n.id, explicit ?? bfsDist.get(n.id) ?? 1)
  }

  // Relax along acyclic hierarchy so indirect paths place grandchild >= child + 1
  for (let i = 0; i < visibleNodes.length; i++) {
    let changed = false
    for (const he of acyclicHier) {
      if (he.isBackEdge || he.flowTo === root.id) continue
      const need = (tierOf.get(he.flowFrom) ?? 0) + 1
      if ((tierOf.get(he.flowTo) ?? 1) < need) {
        tierOf.set(he.flowTo, need)
        changed = true
      }
    }
    if (!changed) break
  }

  // Assemble items + synthetic stub/related edges
  const rootSz = cascadeNodeSize(root, { isRoot: true, zoomMode, indicators, targets })
  const items = [
    {
      ...root,
      isRoot: true,
      tier: 0,
      w: rootSz.w,
      h: rootSz.h,
      collapsibleCount: (childrenByParent.get(root.id) || []).length,
      hiddenDescendantCount: 0,
    },
  ]

  for (const n of visibleNodes) {
    const sz = cascadeNodeSize(n, { zoomMode })
    const kids = (childrenByParent.get(n.id) || []).filter((cid) => rawNodeMap.has(cid))
    items.push({
      ...n,
      tier: Math.max(1, tierOf.get(n.id) ?? 1),
      w: sz.w,
      h: sz.h,
      collapsibleCount: kids.length,
      hiddenDescendantCount: hiddenCountOf.get(n.id) || 0,
    })
  }

  const allEdges = [...visibleEdges]
  for (const s of folded.stubs) {
    const pTier = tierOf.get(s.parentId) ?? 0
    items.push({
      ...s,
      tier: pTier + 1,
      w: CASCADE_GEO.STUB_W,
      h: CASCADE_GEO.STUB_H,
    })
    allEdges.push({
      id: `edge:${s.id}`,
      from_id: s.parentId,
      to_id: s.id,
      predicate: 'hasPart',
      display_label: s.open ? `${s.count} delivered` : `${s.count} delivered`,
      edge_kind: 'stub',
      epistemic: false,
      direction: '->',
      isStubEdge: true,
    })
  }

  const relatedSet = new Set()
  if (showRelated && Array.isArray(relatedNeighbors)) {
    for (const rel of relatedNeighbors) {
      if (!rel?.id || visSet.has(rel.id) || relatedSet.has(rel.id)) continue
      relatedSet.add(rel.id)
      const sz = cascadeNodeSize(rel, { isRelated: true, zoomMode })
      items.push({
        ...rel,
        isRelated: true,
        tier: 1,
        w: sz.w,
        h: sz.h,
      })
      allEdges.push({
        id: `rel:${root.id}:${rel.id}`,
        from_id: root.id,
        to_id: rel.id,
        predicate: 'related',
        display_label: rel.edge_label || 'Related',
        epistemic: false,
        edge_kind: 'structural',
        direction: '<->',
        isRelated: true,
      })
    }
  }

  // Keep stubs and related cards neatly grouped on the right side of their tier
  const stubIds = new Set(folded.stubs.map((s) => s.id))
  const fixedTierOrder = (t) => {
    if (t === 1) {
      return (a, b) => {
        const ra = relatedSet.has(a) ? 2 : stubIds.has(a) ? 1 : 0
        const rb = relatedSet.has(b) ? 2 : stubIds.has(b) ? 1 : 0
        return ra - rb
      }
    }
    return (a, b) => (stubIds.has(a) ? 1 : 0) - (stubIds.has(b) ? 1 : 0)
  }

  const allNodeIds = items.map((i) => i.id)
  const acyclicAll = breakCycles(
    [root.id],
    allNodeIds,
    allEdges.map((e) => {
      const ta = items.find((i) => i.id === e.from_id)?.tier ?? 0
      const tb = items.find((i) => i.id === e.to_id)?.tier ?? 0
      return {
        ...e,
        flowFrom: ta <= tb ? e.from_id : e.to_id,
        flowTo: ta <= tb ? e.to_id : e.from_id,
      }
    }),
  )

  const { placedItems, routedEdges, width, height } = routeLayeredGraph({
    items,
    edges: acyclicAll,
    fixedTierOrder,
    levelGap: CASCADE_GEO.LEVEL_GAP,
  })

  const outNodes = []
  const outStubs = []
  for (const it of placedItems.values()) {
    if (it.isStub) outStubs.push(it)
    else outNodes.push(it)
  }

  const focalIds = outNodes.filter((n) => n.tier <= 1 && !n.isRelated).map((n) => n.id)
  return {
    nodes: outNodes,
    stubs: outStubs,
    mitigations: [],
    edges: routedEdges,
    width,
    height,
    focalIds,
  }
}

/**
 * Spatial overview layout for all Goals in a graph: renders connected Goals
 * in hierarchical tiers along their inter-goal edges and arranges standalone
 * Goals in balanced rows below.
 */
export function layoutGoalsOverview({ goals = [], edges = [], zoomMode = 'Balanced' } = {}) {
  const validGoals = (goals || []).filter((g) => g?.id)
  if (!validGoals.length) {
    return { nodes: [], stubs: [], mitigations: [], edges: [], width: 320, height: 200, focalIds: [] }
  }

  const goalById = new Map(validGoals.map((g) => [g.id, g]))
  const validEdges = (edges || []).filter(
    (e) => e && e.from_id && e.to_id && e.from_id !== e.to_id && goalById.has(e.from_id) && goalById.has(e.to_id),
  )

  const connectedSet = new Set()
  for (const e of validEdges) {
    connectedSet.add(e.from_id)
    connectedSet.add(e.to_id)
  }

  const connectedGoals = validGoals.filter((g) => connectedSet.has(g.id))
  const standaloneGoals = validGoals.filter((g) => !connectedSet.has(g.id))

  let connNodes = []
  let routedEdges = []
  let connWidth = 0
  let connHeight = 0

  if (connectedGoals.length > 0) {
    // Orient each edge parent -> child using the same predicate/direction
    // semantics as layoutGoalCascade, so child->parent links (e.g. a sub-goal
    // that `addresses` its parent) do not invert the hierarchy.
    const orientedEdges = validEdges.map((e) => {
      const dirReverse = e.direction === '<-'
      const semanticFrom = dirReverse ? e.to_id : e.from_id
      const semanticTo = dirReverse ? e.from_id : e.to_id
      const rev = CHILD_TO_PARENT_PREDS.has(e.predicate) || CHILD_TO_PARENT_PREDS.has(e.mechanism)
      const parent = rev ? semanticTo : semanticFrom
      const child = rev ? semanticFrom : semanticTo
      return { ...e, flowFrom: parent, flowTo: child }
    })

    const inDeg = new Map(connectedGoals.map((g) => [g.id, 0]))
    for (const e of orientedEdges) {
      inDeg.set(e.flowTo, (inDeg.get(e.flowTo) || 0) + 1)
    }
    let roots = connectedGoals.filter((g) => (inDeg.get(g.id) || 0) === 0).map((g) => g.id)
    if (!roots.length) roots = [connectedGoals[0].id]

    const acyclicConnected = breakCycles(
      roots,
      connectedGoals.map((g) => g.id),
      orientedEdges,
    )

    const tierOf = new Map(connectedGoals.map((g) => [g.id, 0]))
    const maxPasses = connectedGoals.length
    for (let pass = 0; pass < maxPasses; pass++) {
      let changed = false
      for (const e of acyclicConnected) {
        if (e.isBackEdge) continue
        const nextT = Math.min(8, (tierOf.get(e.flowFrom) ?? 0) + 1)
        if (nextT > (tierOf.get(e.flowTo) ?? 0)) {
          tierOf.set(e.flowTo, nextT)
          changed = true
        }
      }
      if (!changed) break
    }

    const connItems = connectedGoals.map((g) => {
      const sz = cascadeNodeSize(g, { isRoot: false, zoomMode })
      return {
        ...g,
        isOverviewGoal: true,
        tier: tierOf.get(g.id) ?? 0,
        w: sz.w,
        h: sz.h,
      }
    })

    const routed = routeLayeredGraph({
      items: connItems,
      edges: acyclicConnected,
      levelGap: CASCADE_GEO.LEVEL_GAP,
    })
    connNodes = [...routed.placedItems.values()]
    routedEdges = routed.routedEdges
    connWidth = routed.width
    connHeight = routed.height
  }

  // Group standalone Goals into balanced rows beneath any connected band
  const cols = Math.min(4, Math.max(1, standaloneGoals.length))
  const rows = []
  for (let i = 0; i < standaloneGoals.length; i += cols) {
    const slice = standaloneGoals.slice(i, i + cols).map((g) => {
      const sz = cascadeNodeSize(g, { isRoot: false, zoomMode })
      return { ...g, isOverviewGoal: true, w: sz.w, h: sz.h }
    })
    const rowWidth = slice.reduce((acc, item) => acc + item.w, 0) + GAP_X * Math.max(0, slice.length - 1)
    const rowHeight = Math.max(...slice.map((item) => item.h))
    rows.push({ slice, rowWidth, rowHeight })
  }

  const maxRowWidth = rows.length ? Math.max(...rows.map((r) => r.rowWidth)) : 0
  const finalWidth = Math.ceil(Math.max(connWidth, maxRowWidth + PAD * 2, 320))

  const connDx = connNodes.length && finalWidth > connWidth ? Math.round((finalWidth - connWidth) / 2) : 0
  if (connDx !== 0) {
    for (const n of connNodes) {
      n.x += connDx
      n.cx += connDx
    }
    for (const e of routedEdges) {
      if (typeof e.pillX === 'number') e.pillX += connDx
      e.segs = (e.segs || []).map((seg) => seg.map((pt) => ({ x: pt.x + connDx, y: pt.y })))
      e.d = segmentsToPathD(e.segs)
    }
  }

  const standaloneNodes = []
  let yCursor = connNodes.length ? connHeight - PAD + 44 : PAD
  const baseTier = connNodes.length ? Math.max(...connNodes.map((n) => n.tier ?? 0)) + 1 : 0
  rows.forEach((row, rIdx) => {
    let xCursor = Math.max(PAD, Math.round((finalWidth - row.rowWidth) / 2))
    for (const item of row.slice) {
      const x = Math.round(xCursor)
      const y = Math.round(yCursor)
      standaloneNodes.push({
        ...item,
        tier: baseTier + rIdx,
        x,
        y,
        cx: x + item.w / 2,
        bottom: y + item.h,
      })
      xCursor += item.w + GAP_X
    }
    yCursor += row.rowHeight + 28
  })

  const outNodes = [...connNodes, ...standaloneNodes]
  const finalHeight = standaloneNodes.length
    ? Math.ceil(yCursor - 28 + PAD)
    : Math.ceil(Math.max(connHeight, 200))

  return {
    nodes: outNodes,
    stubs: [],
    mitigations: [],
    edges: routedEdges,
    width: finalWidth,
    height: finalHeight,
    focalIds: outNodes.map((n) => n.id),
  }
}

/**
 * Spatial layout for DecisionArgumentGraph (supports both focused argument graph
 * with depth-2 claims + floating edge mitigations and All-Options comparison tree).
 */
export function layoutDecisionGraph({
  decision,
  options = [],
  activeOption = null,
  nodes = [],
  edges = [],
  mode = 'graph',
} = {}) {
  if (mode === 'compare' || mode === 'table') {
    if (!decision) {
      return { nodes: [], stubs: [], mitigations: [], edges: [], width: 320, height: 200, focalIds: [] }
    }
    const decId = decision.id || decision.decision_id
    const decSz = decisionNodeSize(decision, 'decision')
    const items = [
      { ...decision, id: decId, role: 'decision', tier: 0, w: decSz.w, h: decSz.h },
    ]
    const cmpEdges = []
    options.forEach((opt, idx) => {
      const oid = opt.option_id || opt.id
      const sz = decisionNodeSize(opt, 'option')
      items.push({ ...opt, id: oid, option_id: oid, role: 'option', tier: 1, _rankOrder: idx, w: sz.w, h: sz.h })
      cmpEdges.push({
        id: `cmp:${oid}:${decId}`,
        from_id: oid,
        to_id: decId,
        predicate: 'consideredIn',
        display_label: opt.rank ? `Rank #${opt.rank}` : 'Option',
        signal_label: opt.belief_label || null,
        tone: opt.rank === 1 ? 'ok' : opt.rank === 2 ? 'warn' : 'slate',
        epistemic: false,
        direction: '->',
        mitigations: [],
      })
    })
    const { placedItems, routedEdges, width, height } = routeLayeredGraph({
      items,
      edges: cmpEdges,
      fixedTierOrder: (t) =>
        t === 1 ? (a, b) => (items.find((x) => x.id === a)?._rankOrder ?? 0) - (items.find((x) => x.id === b)?._rankOrder ?? 0) : null,
      levelGap: DECISION_GEO.LEVEL_GAP,
    })
    const outNodes = [...placedItems.values()]
    return {
      nodes: outNodes,
      stubs: [],
      mitigations: [],
      edges: routedEdges,
      width,
      height,
      focalIds: outNodes.map((n) => n.id),
    }
  }

  // Anchor on the active option when present; fall back to the Decision Event
  // itself when a decision has 0 linked options so its card & direct claims still lay out.
  const focusNode = activeOption || decision
  const focusRole = activeOption ? 'option' : 'decision'
  const focusRootId = focusNode ? focusNode.id || focusNode.option_id || focusNode.decision_id : null
  if (!focusRootId) {
    return { nodes: [], stubs: [], mitigations: [], edges: [], width: 320, height: 200, focalIds: [] }
  }

  const decisionId = decision ? decision.id || decision.decision_id : null
  const excludedNodeIds = activeOption
    ? new Set(options.map((o) => o.id || o.option_id).filter((id) => id && id !== focusRootId))
    : new Set()
  // The server excludes the Decision Event from `nodes` (it renders as the
  // focus card, not a claim), so never let an argument edge promote it into a
  // bogus raw-id claim card in the BFS below.
  if (decisionId && decisionId !== focusRootId) excludedNodeIds.add(decisionId)
  const nodesById = new Map(nodes.map((n) => [n.id, n]))

  // Keep edges connected to focusRootId or to claims reachable from focusRootId (excluding sibling options)
  const directEdges = edges.filter(
    (e) =>
      (e.to_id === focusRootId || e.from_id === focusRootId) &&
      !excludedNodeIds.has(e.from_id) &&
      !excludedNodeIds.has(e.to_id),
  )
  const tier1Ids = new Set()
  const sideHint = new Map()
  for (const e of directEdges) {
    const cid = e.from_id === focusRootId ? e.to_id : e.from_id
    if (cid === focusRootId) continue
    tier1Ids.add(cid)
    if (!sideHint.has(cid)) sideHint.set(cid, e.mechanism === 'NAND' ? 2 : e.mechanism === 'coherence' ? 1 : 0)
  }

  // BFS depth assignment for depth-2+ claims (Tier 2 sub-arguments underneath Tier 1 claims!)
  const tierOf = new Map([[focusRootId, 0]])
  for (const cid of tier1Ids) tierOf.set(cid, 1)

  const relevantEdges = [...directEdges]
  const seenEdgeKeys = new Set(directEdges.map((e, i) => edgeKeyOf(e, i)))
  let frontier = [...tier1Ids]
  for (let depth = 2; depth <= 3 && frontier.length > 0; depth++) {
    const next = []
    const fSet = new Set(frontier)
    edges.forEach((e, i) => {
      if (excludedNodeIds.has(e.from_id) || excludedNodeIds.has(e.to_id)) return
      if (e.from_id === focusRootId || e.to_id === focusRootId) return
      const touches = fSet.has(e.from_id) || fSet.has(e.to_id)
      if (!touches) return
      const key = edgeKeyOf(e, i)
      if (!seenEdgeKeys.has(key)) {
        seenEdgeKeys.add(key)
        relevantEdges.push(e)
      }
      const other = fSet.has(e.from_id) ? e.to_id : e.from_id
      if (!tierOf.has(other) && other !== focusRootId) {
        tierOf.set(other, depth)
        next.push(other)
      }
    })
    frontier = next
  }

  const focusSz = decisionNodeSize(focusNode, focusRole)
  const items = [
    { ...focusNode, id: focusRootId, role: focusRole, tier: 0, w: focusSz.w, h: focusSz.h },
  ]
  for (const [nid, t] of tierOf) {
    if (nid === focusRootId) continue
    const claim = nodesById.get(nid) || {
      id: nid,
      title: nid,
      ep_state: 'absent',
      belief_label: 'Unmeasured',
    }
    const claimRole = claim.role || 'claim'
    const sz = decisionNodeSize(claim, claimRole)
    const relEdge = relevantEdges.find((e) => e.from_id === nid || e.to_id === nid)
    items.push({
      ...claim,
      role: claimRole,
      mechanism: claim.mechanism || relEdge?.mechanism || 'IMPL',
      tier: t,
      w: sz.w,
      h: sz.h,
    })
  }

  const fixedTierOrder = (t) =>
    t === 1 ? (a, b) => (sideHint.get(a) ?? 0) - (sideHint.get(b) ?? 0) : null

  const acyclicEdges = breakCycles(
    [focusRootId],
    items.map((i) => i.id),
    relevantEdges.map((e) => {
      const ta = tierOf.get(e.from_id) ?? 1
      const tb = tierOf.get(e.to_id) ?? 1
      return {
        ...e,
        flowFrom: ta <= tb ? e.from_id : e.to_id,
        flowTo: ta <= tb ? e.to_id : e.from_id,
      }
    }),
  )

  const base = routeLayeredGraph({
    items,
    edges: acyclicEdges,
    fixedTierOrder,
    levelGap: DECISION_GEO.LEVEL_GAP,
  })

  // Position Floating Relevance Mitigation Cards in left/right wings with dashed arrows hitting edge midpoints
  const placedCards = [...base.placedItems.values()]
  const focalCard = base.placedItems.get(focusRootId)
  const focalCx = focalCard ? focalCard.cx : base.width / 2
  const tier1Cards = placedCards.filter((c) => c.tier === 1)
  const tier1TopY = tier1Cards.length ? Math.min(...tier1Cards.map((c) => c.y)) : (focalCard ? focalCard.bottom + DECISION_GEO.LEVEL_GAP : 240)

  const mitSpecs = []
  for (const edge of base.routedEdges) {
    if (edge.implied || !Array.isArray(edge.mitigations) || edge.mitigations.length === 0) continue
    for (const [mIdx, mit] of edge.mitigations.entries()) {
      const sz = decisionNodeSize(mit, 'mitigation')
      const side = (edge.pillX ?? focalCx) <= focalCx ? 'left' : 'right'
      mitSpecs.push({
        id: mit.id || `${edge._key}:mit:${mIdx}`,
        mit,
        edge,
        side,
        w: sz.w,
        h: sz.h,
        targetX: edge.pillX ?? focalCx,
        targetY: edge.pillY ?? (focalCard ? focalCard.bottom + 36 : 160),
      })
    }
  }

  const placedMitigations = []
  const leftWings = mitSpecs.filter((m) => m.side === 'left').sort((a, b) => a.targetY - b.targetY)
  const rightWings = mitSpecs.filter((m) => m.side === 'right').sort((a, b) => a.targetY - b.targetY)

  function placeWing(list, side) {
    let lastBottom = -Infinity
    for (const spec of list) {
      let y = Math.max(PAD, Math.round(spec.targetY - spec.h * 0.6))
      if (y < lastBottom + 14) y = lastBottom + 14
      // Keep single/first wing cards sitting cleanly in the open corridor beside Option above Tier-1 claims
      if (spec.targetY < tier1TopY && y + spec.h > tier1TopY - 10 && lastBottom === -Infinity) {
        y = Math.max(PAD, tier1TopY - spec.h - 14)
      }
      lastBottom = y + spec.h

      // Find horizontal clearance outside every card overlapping this Y band
      const yLo = y - 16
      const yHi = y + spec.h + 16
      const overlapping = placedCards.filter((c) => !(c.y + c.h < yLo || c.y > yHi))
      let x
      if (side === 'left') {
        const minL = overlapping.length
          ? Math.min(...overlapping.map((c) => c.x))
          : (focalCard?.x ?? base.width / 2)
        x = minL - 54 - spec.w
      } else {
        const maxR = overlapping.length
          ? Math.max(...overlapping.map((c) => c.x + c.w))
          : (focalCard ? focalCard.x + focalCard.w : base.width / 2)
        x = maxR + 54
      }

      placedMitigations.push({
        ...spec,
        x: Math.round(x),
        y: Math.round(y),
      })
    }
  }

  placeWing(leftWings, 'left')
  placeWing(rightWings, 'right')

  // Normalize all coordinates cleanly so minX >= PAD and minY >= PAD
  let minX = PAD
  let maxX = base.width - PAD
  let maxY = base.height - PAD
  for (const c of placedCards) {
    minX = Math.min(minX, c.x)
    maxX = Math.max(maxX, c.x + c.w)
    maxY = Math.max(maxY, c.y + c.h)
  }
  for (const m of placedMitigations) {
    minX = Math.min(minX, m.x)
    maxX = Math.max(maxX, m.x + m.w)
    maxY = Math.max(maxY, m.y + m.h)
  }

  const dx = minX < PAD ? PAD - minX : 0
  if (dx !== 0) {
    for (const c of placedCards) {
      c.x += dx
      c.cx += dx
    }
    for (const m of placedMitigations) {
      m.x += dx
      m.targetX += dx
    }
    for (const e of base.routedEdges) {
      e.pillX += dx
      e.segs = (e.segs || []).map((seg) => seg.map((pt) => ({ x: pt.x + dx, y: pt.y })))
      e.d = segmentsToPathD(e.segs)
    }
  }

  // Finalize mitigation dashed curved arrows pointing right at their target edge pill
  for (const m of placedMitigations) {
    const startX = m.side === 'left' ? m.x + m.w : m.x
    // Use near-top exit if mitigation card sits below targetY so curve clears Tier-1 claim cards
    const startY = m.y > m.targetY ? m.y + 18 : m.y + Math.round(m.h * 0.62)
    const endX = m.side === 'left' ? m.targetX - 10 : m.targetX + 10
    const endY = m.targetY
    const cx = startX + (endX - startX) * 0.56
    const ctrl2Y = m.y > m.targetY ? endY : startY
    const segs = [[{ x: startX, y: startY }, { x: cx, y: Math.min(startY, endY) }, { x: endX, y: ctrl2Y }, { x: endX, y: endY }]]
    m.arrowSegs = segs
    m.arrowD = segmentsToPathD(segs)
  }

  return {
    nodes: placedCards,
    stubs: [],
    mitigations: placedMitigations,
    edges: base.routedEdges,
    width: Math.ceil(Math.max(base.width + dx, maxX + dx + PAD)),
    height: Math.ceil(Math.max(base.height, maxY + PAD)),
    focalIds: placedCards.filter((c) => c.tier <= 1).map((c) => c.id),
  }
}

/**
 * Upstream + downstream causal lineage of `focusId` for Kanvas-style focus dimming.
 */
export function computeLineage(focusId, edges = []) {
  const nodeIds = new Set([focusId])
  const edgeIds = new Set()
  if (!focusId) return { nodeIds, edgeIds }

  const outMap = new Map()
  const inMap = new Map()
  for (const e of edges) {
    if (e.implied) continue
    const eid = e.id || e._key
    if (!outMap.has(e.from_id)) outMap.set(e.from_id, [])
    if (!inMap.has(e.to_id)) inMap.set(e.to_id, [])
    outMap.get(e.from_id).push({ next: e.to_id, eid })
    inMap.get(e.to_id).push({ next: e.from_id, eid })
  }

  const walk = (map) => {
    const seen = new Set([focusId])
    const stack = [focusId]
    while (stack.length) {
      const cur = stack.pop()
      for (const item of map.get(cur) || []) {
        if (item.eid) edgeIds.add(item.eid)
        if (!seen.has(item.next)) {
          seen.add(item.next)
          nodeIds.add(item.next)
          stack.push(item.next)
        }
      }
    }
  }
  walk(outMap)
  walk(inMap)

  // Reveal direct implied transitive links touching focusId when focused
  for (const e of edges) {
    if (!e.implied) continue
    if (e.from_id === focusId || e.to_id === focusId) {
      edgeIds.add(e.id || e._key)
      nodeIds.add(e.from_id)
      nodeIds.add(e.to_id)
    }
  }

  return { nodeIds, edgeIds }
}

/**
 * Compute initial pan/zoom framing clamping minimum initial fit at READABLE_ZOOM (0.7)
 * around `focalIds` so titles stay legible immediately.
 */
export function computeInitialViewport({
  layout,
  roomWidth = 900,
  roomHeight = 520,
  focalIds = null,
  readableZoom = READABLE_ZOOM,
} = {}) {
  if (!layout || !layout.width || !layout.height) {
    return { k: 1, x: 24, y: 20 }
  }
  const marginX = 28
  const marginTop = 48
  const marginBottom = 36
  const rw = Math.max(240, roomWidth - marginX * 2)
  const rh = Math.max(240, roomHeight - marginTop - marginBottom)
  const fitK = Math.min(rw / layout.width, rh / layout.height, 1.0)
  if (fitK >= readableZoom) {
    const k = Math.round(clamp(fitK, readableZoom, 1.0) * 100) / 100
    return {
      k,
      x: Math.round(marginX + (rw - layout.width * k) / 2),
      y: Math.round(marginTop + Math.max(0, (rh - layout.height * k) / 2)),
    }
  }

  const k = readableZoom
  const targetIds = focalIds && focalIds.length ? focalIds : layout.focalIds || []
  const focalNodes = (layout.nodes || []).filter((n) => targetIds.includes(n.id))
  const refNodes = focalNodes.length ? focalNodes : (layout.nodes || [])
  if (refNodes.length === 0) return { k, x: marginX, y: marginTop }

  const bx0 = Math.min(...refNodes.map((n) => n.x)) - PAD / 2
  const by0 = Math.min(...refNodes.map((n) => n.y)) - PAD / 2
  const bx1 = Math.max(...refNodes.map((n) => n.x + n.w)) + PAD / 2
  const by1 = Math.max(...refNodes.map((n) => n.y + n.h)) + PAD / 2

  if (focalNodes.length === 0 && ((bx1 - bx0) * k > rw || (by1 - by0) * k > rh)) {
    const topY = Math.min(...refNodes.map((n) => n.y))
    const topBand = refNodes.filter((n) => n.y <= topY + 260)
    const ax = Math.min(...topBand.map((n) => n.x)) - PAD / 2
    const ay = topY - PAD / 2
    const placeAnchored = (margin, roomLen, totalLen, anchor) => {
      if (totalLen * k <= roomLen) return margin + (roomLen - totalLen * k) / 2
      return margin - clamp(anchor * k, 0, Math.max(0, totalLen * k - roomLen))
    }
    return {
      k,
      x: Math.round(placeAnchored(marginX, rw, layout.width, ax)),
      y: Math.round(placeAnchored(marginTop, rh, layout.height, ay)),
    }
  }

  const placeAxis = (margin, roomLen, totalLen, a0, a1) => {
    if (totalLen * k <= roomLen) return margin + (roomLen - totalLen * k) / 2
    const centerShift = ((a0 + a1) * k - roomLen) / 2
    const from = (a1 - a0) * k <= roomLen ? centerShift : a0 * k
    return margin - clamp(from, 0, Math.max(0, totalLen * k - roomLen))
  }

  return {
    k,
    x: Math.round(placeAxis(marginX, rw, layout.width, bx0, bx1)),
    y: Math.round(placeAxis(marginTop, rh, layout.height, by0, by1)),
  }
}

function sampleSegments(segs) {
  if (!segs || segs.length === 0) return []
  const pts = [{ x: segs[0][0].x, y: segs[0][0].y }]
  for (const [p0, c1, c2, p3] of segs) {
    const n = clamp(Math.ceil(Math.hypot(p3.x - p0.x, p3.y - p0.y) / 8), 4, 200)
    for (let i = 1; i <= n; i++) pts.push(cubicPointAt(i / n, p0, c1, c2, p3))
  }
  return pts
}

/**
 * Headless Kanvas-style clutter measurement over a computed layout:
 * detects arrows running behind intermediate cards and crossing edge pairs.
 */
export function computeLayoutMetrics(layout) {
  const boxes = [
    ...(layout?.nodes || []).map((n) => ({ id: n.id, x: n.x, y: n.y, w: n.w, h: n.h })),
    ...(layout?.stubs || []).map((s) => ({ id: s.id, x: s.x, y: s.y, w: s.w, h: s.h })),
    ...(layout?.mitigations || []).map((m) => ({ id: m.id, x: m.x, y: m.y, w: m.w, h: m.h })),
  ]

  const drawn = (layout?.edges || []).filter((e) => !e.implied && Array.isArray(e.segs) && e.segs.length > 0)
  const sampled = drawn.map((e) => {
    const pts = sampleSegments(e.segs)
    const xs = pts.map((p) => p.x)
    const ys = pts.map((p) => p.y)
    return {
      edge: e,
      pts,
      box: [Math.min(...xs), Math.min(...ys), Math.max(...xs), Math.max(...ys)],
    }
  })

  const behind = []
  let length = 0
  for (const item of sampled) {
    for (let i = 1; i < item.pts.length; i++) {
      length += Math.hypot(item.pts[i].x - item.pts[i - 1].x, item.pts[i].y - item.pts[i - 1].y)
    }
    const hitCards = []
    for (const b of boxes) {
      if (b.id === item.edge.from_id || b.id === item.edge.to_id) continue
      if (
        item.pts.some(
          (p) => p.x > b.x + 2 && p.x < b.x + b.w - 2 && p.y > b.y + 2 && p.y < b.y + b.h - 2,
        )
      ) {
        hitCards.push(b.id)
      }
    }
    if (hitCards.length > 0) {
      behind.push({ from: item.edge.from_id, to: item.edge.to_id, cards: hitCards })
    }
  }

  for (const m of layout?.mitigations || []) {
    if (!m.arrowSegs) continue
    const pts = sampleSegments(m.arrowSegs)
    const hitCards = []
    for (const b of boxes) {
      if (b.id === m.id) continue
      if (pts.some((p) => p.x > b.x + 2 && p.x < b.x + b.w - 2 && p.y > b.y + 2 && p.y < b.y + b.h - 2)) {
        hitCards.push(b.id)
      }
    }
    if (hitCards.length > 0) behind.push({ from: m.id, to: m.edge?.id || 'pill', cards: hitCards })
  }

  const side = (p, q, r) => Math.sign((q.x - p.x) * (r.y - p.y) - (q.y - p.y) * (r.x - p.x))
  const segCross = (a, b, c, d) => side(a, b, c) * side(a, b, d) < 0 && side(c, d, a) * side(c, d, b) < 0
  const crossings = []
  for (let i = 0; i < sampled.length; i++) {
    for (let j = i + 1; j < sampled.length; j++) {
      const A = sampled[i]
      const B = sampled[j]
      if (
        A.edge.from_id === B.edge.from_id ||
        A.edge.from_id === B.edge.to_id ||
        A.edge.to_id === B.edge.from_id ||
        A.edge.to_id === B.edge.to_id
      ) {
        continue
      }
      if (A.box[0] > B.box[2] || B.box[0] > A.box[2] || A.box[1] > B.box[3] || B.box[1] > A.box[3]) {
        continue
      }
      let hit = false
      for (let a = 1; a < A.pts.length && !hit; a++) {
        for (let b = 1; b < B.pts.length && !hit; b++) {
          hit = segCross(A.pts[a - 1], A.pts[a], B.pts[b - 1], B.pts[b])
        }
      }
      if (hit) crossings.push([`${A.edge.from_id}>${A.edge.to_id}`, `${B.edge.from_id}>${B.edge.to_id}`])
    }
  }

  const cardArea = boxes.reduce((s, b) => s + b.w * b.h, 0)
  const space = cardArea ? Math.round((10 * (layout.width || 1) * (layout.height || 1)) / cardArea) / 10 : 0
  return {
    arrows: drawn.length,
    crossings: crossings.length,
    behind: behind.length,
    length: Math.round(length),
    space,
    detail: { crossings, behind },
  }
}

const RANK_MODEL_ROLES = new Set(['containment', 'flow', 'gate', 'stewardship'])
const MODEL_EDGE_TONE = {
  feedback: 'bad',
  gate: 'warn',
  containment: 'cyan',
  flow: 'ok',
  stewardship: 'slate',
  epistemic: 'cyan',
}

function modelNodeSize(item, { isFocal = false, isKind = false } = {}) {
  if (isKind) {
    const lines = estimateTitleLines(item?.kind_label || item?.title, 22)
    return { w: 224, h: 78 + lines * 18 }
  }
  const ownerH = Array.isArray(item?.owners) && item.owners.length > 0 ? 22 : 0
  const stageH = item?.pipeline_stage ? 18 : 0
  if (isFocal) {
    const lines = estimateTitleLines(item?.title, 26)
    return { w: 296, h: 108 + lines * 20 + ownerH + stageH }
  }
  const lines = estimateTitleLines(item?.title, 23)
  return { w: 236, h: 86 + lines * 18 + ownerH + stageH }
}

function decorateModelEdge(edge, fromId, toId) {
  const role = edge.visual_role || 'related'
  const isFeedback = role === 'feedback'
  const isRelated = role === 'related'
  return {
    ...edge,
    from_id: fromId,
    to_id: toId,
    tone: edge.tone || MODEL_EDGE_TONE[role] || 'slate',
    isBackEdge: Boolean(edge.is_back_edge || isFeedback),
    isRelated: Boolean(edge.isRelated || isRelated),
    edge_kind: role === 'gate' ? 'direct' : (edge.edge_kind || 'structural'),
  }
}

function orientRankEdge(edge) {
  const role = edge.visual_role || 'related'
  if (role === 'stewardship') {
    return { flowFrom: edge.to_id, flowTo: edge.from_id }
  }
  if (role === 'containment') {
    const parentToChild = edge.containment_dir !== 'child_to_parent'
    return {
      flowFrom: parentToChild ? edge.from_id : edge.to_id,
      flowTo: parentToChild ? edge.to_id : edge.from_id,
    }
  }
  if (edge.direction === '<-') {
    return { flowFrom: edge.to_id, flowTo: edge.from_id }
  }
  return { flowFrom: edge.from_id, flowTo: edge.to_id }
}

function routeConnectedAndStandalone({ items, edges, levelGap = 86 }) {
  const validIds = new Set(items.map((it) => it.id))
  const visibleEdges = edges.filter(
    (e) => validIds.has(e.from_id) && validIds.has(e.to_id) && e.from_id !== e.to_id,
  )

  const connectedSet = new Set()
  for (const e of visibleEdges) {
    connectedSet.add(e.from_id)
    connectedSet.add(e.to_id)
  }

  const connectedItems = items.filter((it) => connectedSet.has(it.id))
  const standaloneItems = items.filter((it) => !connectedSet.has(it.id))

  let connNodes = []
  let routedEdges = []
  let connWidth = 0
  let connHeight = 0

  if (connectedItems.length > 0) {
    const routeComponent = (compItems, compEdges) => {
      const rankCandidates = compEdges
        .filter((e) => RANK_MODEL_ROLES.has(e.visual_role))
        .map((e) => ({ ...e, ...orientRankEdge(e) }))

      const inDeg = new Map(compItems.map((it) => [it.id, 0]))
      for (const re of rankCandidates) {
        inDeg.set(re.flowTo, (inDeg.get(re.flowTo) || 0) + 1)
      }
      let roots = compItems.filter((it) => (inDeg.get(it.id) || 0) === 0).map((it) => it.id)
      if (!roots.length) roots = [compItems[0].id]

      const acyclicRank = breakCycles(roots, compItems.map((it) => it.id), rankCandidates)
      const tierOf = new Map(compItems.map((it) => [it.id, 0]))
      for (let pass = 0; pass < compItems.length; pass++) {
        let changed = false
        for (const re of acyclicRank) {
          if (re.isBackEdge) continue
          const nextT = Math.min(8, (tierOf.get(re.flowFrom) ?? 0) + 1)
          if (nextT > (tierOf.get(re.flowTo) ?? 0)) {
            tierOf.set(re.flowTo, nextT)
            changed = true
          }
        }
        if (!changed) break
      }

      const tieredConnected = compItems.map((it) => ({ ...it, tier: tierOf.get(it.id) ?? 0 }))
      const finalEdges = compEdges.map((e) => {
        const ta = tierOf.get(e.from_id) ?? 0
        const tb = tierOf.get(e.to_id) ?? 0
        const isFeedback = e.visual_role === 'feedback'
        return {
          ...e,
          isBackEdge: Boolean(
            e.isBackEdge
            || isFeedback
            || (RANK_MODEL_ROLES.has(e.visual_role) && orientRankEdge(e).flowFrom !== (ta <= tb ? e.from_id : e.to_id) && ta !== tb),
          ),
        }
      })

      const routed = routeLayeredGraph({
        items: tieredConnected,
        edges: finalEdges,
        levelGap,
      })
      return {
        nodes: [...routed.placedItems.values()],
        edges: routed.routedEdges,
        width: routed.width,
        height: routed.height,
        itemCount: compItems.length,
        firstId: String(compItems[0]?.id || ''),
      }
    }

    const orderIndex = new Map(connectedItems.map((it, idx) => [it.id, idx]))
    const adj = new Map(connectedItems.map((it) => [it.id, []]))
    for (const e of visibleEdges) {
      adj.get(e.from_id)?.push(e.to_id)
      adj.get(e.to_id)?.push(e.from_id)
    }
    const visited = new Set()
    const components = []
    for (const item of connectedItems) {
      if (visited.has(item.id)) continue
      const compIds = new Set()
      const queue = [item.id]
      visited.add(item.id)
      for (let qi = 0; qi < queue.length; qi++) {
        const cur = queue[qi]
        compIds.add(cur)
        for (const nxt of adj.get(cur) || []) {
          if (!visited.has(nxt)) {
            visited.add(nxt)
            queue.push(nxt)
          }
        }
      }
      const compItems = connectedItems
        .filter((it) => compIds.has(it.id))
        .sort((a, b) => (orderIndex.get(a.id) ?? 0) - (orderIndex.get(b.id) ?? 0))
      const compEdges = visibleEdges.filter((e) => compIds.has(e.from_id) && compIds.has(e.to_id))
      components.push({ compItems, compEdges })
    }

    if (components.length === 1) {
      const routed = routeComponent(components[0].compItems, components[0].compEdges)
      connNodes = routed.nodes
      routedEdges = routed.edges
      connWidth = routed.width
      connHeight = routed.height
    } else {
      const COMP_GAP_X = 48
      const COMP_GAP_Y = 56
      const routedComps = components
        .map((c) => routeComponent(c.compItems, c.compEdges))
        .sort((a, b) => b.itemCount - a.itemCount || a.firstId.localeCompare(b.firstId))
      const targetRowW = Math.max(1320, ...routedComps.map((c) => c.width))
      const compRows = []
      let curRow = []
      let curRowW = 0
      for (const rc of routedComps) {
        const nextW = curRow.length === 0 ? rc.width : curRowW + COMP_GAP_X + rc.width
        if (curRow.length > 0 && nextW > targetRowW) {
          compRows.push({ comps: curRow, rowWidth: curRowW, rowHeight: Math.max(...curRow.map((x) => x.height)) })
          curRow = [rc]
          curRowW = rc.width
        } else {
          curRow.push(rc)
          curRowW = nextW
        }
      }
      if (curRow.length > 0) {
        compRows.push({ comps: curRow, rowWidth: curRowW, rowHeight: Math.max(...curRow.map((x) => x.height)) })
      }
      connWidth = Math.max(...compRows.map((r) => r.rowWidth), 320)
      let compY = 0
      for (const row of compRows) {
        let compX = Math.max(0, Math.round((connWidth - row.rowWidth) / 2))
        for (const rc of row.comps) {
          const dx = compX
          const dy = compY
          for (const n of rc.nodes) {
            n.x += dx
            n.y += dy
            n.cx += dx
            n.bottom += dy
            connNodes.push(n)
          }
          for (const e of rc.edges) {
            if (typeof e.pillX === 'number') e.pillX += dx
            if (typeof e.pillY === 'number') e.pillY += dy
            e.segs = (e.segs || []).map((seg) => seg.map((pt) => ({ x: pt.x + dx, y: pt.y + dy })))
            e.d = segmentsToPathD(e.segs)
            routedEdges.push(e)
          }
          compX += rc.width + COMP_GAP_X
        }
        compY += row.rowHeight + COMP_GAP_Y
      }
      connHeight = Math.max(compY - COMP_GAP_Y, 200)
    }
  }

  const targetStandaloneW = Math.max(connWidth, 1280)
  const maxCardW = standaloneItems.length ? Math.max(...standaloneItems.map((it) => it.w)) : 224
  const cols = Math.min(
    6,
    Math.max(4, Math.floor((targetStandaloneW - PAD * 2 + GAP_X) / (maxCardW + GAP_X))),
    Math.max(1, standaloneItems.length),
  )
  const rows = []
  for (let i = 0; i < standaloneItems.length; i += cols) {
    const slice = standaloneItems.slice(i, i + cols)
    const rowWidth = slice.reduce((acc, item) => acc + item.w, 0) + GAP_X * Math.max(0, slice.length - 1)
    const rowHeight = Math.max(...slice.map((item) => item.h))
    rows.push({ slice, rowWidth, rowHeight })
  }

  const maxRowWidth = rows.length ? Math.max(...rows.map((r) => r.rowWidth)) : 0
  const finalWidth = Math.ceil(Math.max(connWidth, maxRowWidth + PAD * 2, 320))

  const connDx = connNodes.length && finalWidth > connWidth ? Math.round((finalWidth - connWidth) / 2) : 0
  if (connDx !== 0) {
    for (const n of connNodes) {
      n.x += connDx
      n.cx += connDx
    }
    for (const e of routedEdges) {
      if (typeof e.pillX === 'number') e.pillX += connDx
      e.segs = (e.segs || []).map((seg) => seg.map((pt) => ({ x: pt.x + connDx, y: pt.y })))
      e.d = segmentsToPathD(e.segs)
    }
  }

  const standaloneNodes = []
  let yCursor = connNodes.length ? connHeight - PAD + 44 : PAD
  const baseTier = connNodes.length ? Math.max(...connNodes.map((n) => n.tier ?? 0)) + 1 : 0
  rows.forEach((row, rIdx) => {
    let xCursor = Math.max(PAD, Math.round((finalWidth - row.rowWidth) / 2))
    for (const item of row.slice) {
      const x = Math.round(xCursor)
      const y = Math.round(yCursor)
      standaloneNodes.push({
        ...item,
        tier: baseTier + rIdx,
        x,
        y,
        cx: x + item.w / 2,
        bottom: y + item.h,
      })
      xCursor += item.w + GAP_X
    }
    yCursor += row.rowHeight + 28
  })

  const outNodes = [...connNodes, ...standaloneNodes]
  const finalHeight = standaloneNodes.length
    ? Math.ceil(yCursor - 28 + PAD)
    : Math.ceil(Math.max(connHeight, 200))

  return {
    nodes: outNodes,
    stubs: [],
    mitigations: [],
    edges: routedEdges,
    width: finalWidth,
    height: finalHeight,
    focalIds: outNodes.map((n) => n.id),
  }
}

/**
 * Spatial Level-0 Business Model Blueprint across active SKOS Kinds.
 * Uses only structural rank roles (containment, flow, gate) for layer depth so
 * problem/risk feedback loops never invert or scramble architectural tiers.
 */
export function layoutModelBlueprint({ kinds = [], edges = [], showFeedback = true } = {}) {
  const validKinds = (kinds || []).filter((k) => k?.canonical_kind)
  if (!validKinds.length) {
    return { nodes: [], stubs: [], mitigations: [], edges: [], width: 320, height: 200, focalIds: [] }
  }

  const selfLoopsByKind = new Map()
  const filteredEdges = []
  for (const e of edges || []) {
    if (!e?.from_kind || !e?.to_kind) continue
    if (e.from_kind === e.to_kind || e.is_self_loop) {
      selfLoopsByKind.set(e.from_kind, (selfLoopsByKind.get(e.from_kind) || 0) + (e.edge_count || 1))
      continue
    }
    if (!showFeedback && e.visual_role === 'feedback') continue
    filteredEdges.push(decorateModelEdge(e, e.from_kind, e.to_kind))
  }

  const items = validKinds.map((k) => {
    const sz = modelNodeSize(k, { isKind: true })
    return {
      ...k,
      id: k.canonical_kind,
      title: k.kind_label || k.canonical_kind,
      internal_edge_count: selfLoopsByKind.get(k.canonical_kind) || 0,
      isModelKind: true,
      w: sz.w,
      h: sz.h,
    }
  })

  return routeConnectedAndStandalone({ items, edges: filteredEdges, levelGap: 88 })
}

/**
 * Spatial Level-1 layout for instances of a single SKOS kind (or small <=25 graphs).
 */
export function layoutModelInstances({ instances = [], edges = [], showFeedback = true } = {}) {
  const valid = (instances || []).filter((n) => n?.id)
  if (!valid.length) {
    return { nodes: [], stubs: [], mitigations: [], edges: [], width: 320, height: 200, focalIds: [] }
  }

  const items = valid.map((n) => {
    const sz = modelNodeSize(n)
    return { ...n, w: sz.w, h: sz.h }
  })
  const preparedEdges = (edges || [])
    .filter((e) => e?.from_id && e?.to_id && e.from_id !== e.to_id && (showFeedback || e.visual_role !== 'feedback'))
    .map((e) => decorateModelEdge(e, e.from_id, e.to_id))

  return routeConnectedAndStandalone({ items, edges: preparedEdges, levelGap: 84 })
}

/**
 * Spatial Level-1 Entity Neighborhood layout:
 * Places upstream parents/providers/goals at Tier 0, focal entity at Tier 1,
 * and downstream children/gates/problems/related nodes below.
 */
export function layoutEntityNeighborhood({ entity, nodes = [], edges = [], showFeedback = true } = {}) {
  if (!entity?.id) {
    return { nodes: [], stubs: [], mitigations: [], edges: [], width: 320, height: 200, focalIds: [] }
  }
  const focusId = entity.id
  const nodeMap = new Map((nodes || []).filter((n) => n?.id && n.id !== focusId).map((n) => [n.id, n]))
  const validIds = new Set([focusId, ...nodeMap.keys()])

  const visibleEdges = (edges || [])
    .filter(
      (e) =>
        e?.from_id &&
        e?.to_id &&
        e.from_id !== e.to_id &&
        validIds.has(e.from_id) &&
        validIds.has(e.to_id) &&
        (showFeedback || e.visual_role !== 'feedback'),
    )
    .map((e) => decorateModelEdge(e, e.from_id, e.to_id))

  const upstreamIds = new Set()
  const downstreamIds = new Set()
  for (const e of visibleEdges) {
    if (e.from_id !== focusId && e.to_id !== focusId) continue
    const otherId = e.from_id === focusId ? e.to_id : e.from_id
    const role = e.visual_role || 'related'
    if (role === 'feedback' || role === 'epistemic' || role === 'related' || e.predicate === 'consideredIn' || e.predicate === 'selectedIn') {
      downstreamIds.add(otherId)
      continue
    }
    if (role === 'containment') {
      const parentId = e.containment_dir === 'child_to_parent' ? e.to_id : e.from_id
      if (parentId === otherId) upstreamIds.add(otherId)
      else downstreamIds.add(otherId)
      continue
    }
    if (e.predicate === 'addresses' && e.from_id === focusId) {
      upstreamIds.add(otherId)
      continue
    }
    if (role === 'flow') {
      const flowSrc = e.direction === '<-' ? e.to_id : e.from_id
      if (flowSrc === otherId && e.predicate !== 'producedBy') {
        upstreamIds.add(otherId)
      } else {
        downstreamIds.add(otherId)
      }
      continue
    }
    downstreamIds.add(otherId)
  }

  const rawItems = [
    { ...entity, isFocal: true, rawTier: 1, ...modelNodeSize(entity, { isFocal: true }) },
  ]
  for (const [nid, n] of nodeMap) {
    const rawTier = upstreamIds.has(nid) ? 0 : downstreamIds.has(nid) ? 2 : 2
    rawItems.push({ ...n, rawTier, ...modelNodeSize(n) })
  }

  // Re-index occupied tiers densely (0..k) so routeLayeredGraph never reserves an empty top strip
  const occupiedTiers = [...new Set(rawItems.map((it) => it.rawTier))].sort((a, b) => a - b)
  const tierRemap = new Map(occupiedTiers.map((t, idx) => [t, idx]))
  const items = rawItems.map((it) => ({ ...it, tier: tierRemap.get(it.rawTier) ?? 0 }))

  const tierOf = new Map(items.map((it) => [it.id, it.tier]))
  const routedInputEdges = visibleEdges.map((e) => {
    const ta = tierOf.get(e.from_id) ?? 0
    const tb = tierOf.get(e.to_id) ?? 0
    return {
      ...e,
      isBackEdge: Boolean(e.visual_role === 'feedback' || (ta > tb && e.visual_role !== 'containment' && e.predicate !== 'addresses')),
    }
  })

  const { placedItems, routedEdges, width, height } = routeLayeredGraph({
    items,
    edges: routedInputEdges,
    levelGap: 84,
  })
  const outNodes = [...placedItems.values()]
  return {
    nodes: outNodes,
    stubs: [],
    mitigations: [],
    edges: routedEdges,
    width,
    height,
    focalIds: [focusId],
  }
}

function elbowH(x1, y1, x2, y2, radius = 10) {
  const mx = Math.round((x1 + x2) / 2)
  const dy = y2 - y1
  if (Math.abs(dy) < 2) {
    const seg = [{ x: x1, y: y1 }, { x: x2, y: y2 }]
    return { d: `M ${x1} ${y1} L ${x2} ${y2}`, segs: [seg], pillX: mx, pillY: y1 }
  }
  const r = Math.min(radius, Math.abs(dy) / 2, Math.abs(x2 - x1) / 2)
  const sy = Math.sign(dy)
  const sx = x2 >= x1 ? 1 : -1
  const d = [
    `M ${x1} ${y1}`,
    `L ${mx - sx * r} ${y1}`,
    `Q ${mx} ${y1} ${mx} ${y1 + sy * r}`,
    `L ${mx} ${y2 - sy * r}`,
    `Q ${mx} ${y2} ${mx + sx * r} ${y2}`,
    `L ${x2} ${y2}`,
  ].join(' ')
  return {
    d,
    segs: [[{ x: x1, y: y1 }, { x: mx, y: y1 }, { x: mx, y: y2 }, { x: x2, y: y2 }]],
    pillX: mx,
    pillY: Math.round((y1 + y2) / 2),
  }
}

function elbowV(x1, y1, x2, y2, radius = 10) {
  const my = Math.round((y1 + y2) / 2)
  const dx = x2 - x1
  if (Math.abs(dx) < 2) {
    const seg = [{ x: x1, y: y1 }, { x: x2, y: y2 }]
    return { d: `M ${x1} ${y1} L ${x2} ${y2}`, segs: [seg], pillX: x1, pillY: my }
  }
  const r = Math.min(radius, Math.abs(dx) / 2, Math.abs(y2 - y1) / 2)
  const sx = Math.sign(dx)
  const sy = y2 >= y1 ? 1 : -1
  const d = [
    `M ${x1} ${y1}`,
    `L ${x1} ${my - sy * r}`,
    `Q ${x1} ${my} ${x1 + sx * r} ${my}`,
    `L ${x2 - sx * r} ${my}`,
    `Q ${x2} ${my} ${x2} ${my + sy * r}`,
    `L ${x2} ${y2}`,
  ].join(' ')
  return {
    d,
    segs: [[{ x: x1, y: y1 }, { x: x1, y: my }, { x: x2, y: my }, { x: x2, y: y2 }]],
    pillX: Math.round((x1 + x2) / 2),
    pillY: my,
  }
}

function bezierH(x1, y1, x2, y2) {
  const span = Math.max(40, Math.abs(x2 - x1) * 0.48)
  const c1x = x2 >= x1 ? x1 + span : x1 - span
  const c2x = x2 >= x1 ? x2 - span : x2 + span
  const d = `M ${x1} ${y1} C ${Math.round(c1x)} ${y1}, ${Math.round(c2x)} ${y2}, ${x2} ${y2}`
  const segs = [[
    { x: x1, y: y1 },
    { x: Math.round(x1 + (x2 - x1) * 0.25), y: Math.round(y1 + (y2 - y1) * 0.15) },
    { x: Math.round((x1 + x2) / 2), y: Math.round((y1 + y2) / 2) },
    { x: Math.round(x1 + (x2 - x1) * 0.75), y: Math.round(y1 + (y2 - y1) * 0.85) },
    { x: x2, y: y2 },
  ]]
  return { d, segs, pillX: Math.round((x1 + x2) / 2), pillY: Math.round((y1 + y2) / 2) }
}

function orientGoalEdge(edge) {
  const rev = CHILD_TO_PARENT_PREDS.has(edge?.predicate) || CHILD_TO_PARENT_PREDS.has(edge?.mechanism)
  const dirRev = edge?.direction === '<-'
  const flip = rev !== dirRev
  return {
    flowFrom: flip ? edge.to_id : edge.from_id,
    flowTo: flip ? edge.from_id : edge.to_id,
  }
}

function goalMindMapNodeSize(goal, zoomMode = 'Balanced') {
  const w = zoomMode === 'Overview' ? 228 : 252
  const titleLines = estimateTitleLines(goal?.title, zoomMode === 'Overview' ? 22 : 24)
  const hasOwners = Array.isArray(goal?.owners) && goal.owners.length > 0
  const hasCounts = Number(goal?.open_work_count || 0) > 0 || Number(goal?.closed_work_count || 0) > 0
  const base = zoomMode === 'Overview' ? 70 : 84
  return {
    w,
    h: base + titleLines * 18 + (hasOwners ? 24 : 18) + (hasCounts ? 20 : 0),
  }
}

function personCardSize(person) {
  const lines = estimateTitleLines(person?.title, 23)
  const agentCount = Array.isArray(person?.delegated_agents) ? person.delegated_agents.length : 0
  const agentRows = agentCount > 0 ? Math.min(3, Math.ceil(agentCount / 2)) : 0
  const hasOrg = (Array.isArray(person?.roles) && person.roles.length > 0) || (Array.isArray(person?.teams) && person.teams.length > 0)
  return {
    w: 248,
    h: 84 + lines * 18 + (hasOrg ? 18 : 0) + (agentRows > 0 ? 22 + agentRows * 22 : 0),
  }
}

/**
 * Left -> Right People -> Goals Graph layout:
 * - Lane 0: People & Teams (+ anchored dashed Unowned gap node when unownedGoalIds.length > 0)
 * - Lane 1: Primary Goals
 * - Lane 2+: Sub-Goals ordered by DAG depth
 */
export function layoutPeopleGoalsGraph({
  people = [],
  goals = [],
  ownershipEdges = [],
  goalEdges = [],
  unownedGoalIds = [],
  orientation = 'lr',
} = {}) {
  void orientation
  const validPeople = (people || []).filter((p) => p?.id)
  const validGoals = (goals || []).filter((g) => g?.id)
  const unownedList = [...new Set((unownedGoalIds || []).filter((id) => validGoals.some((g) => g.id === id)))]
  const hasUnowned = unownedList.length > 0
  const peopleIds = new Set(validPeople.map((p) => p.id))
  const goalIds = new Set(validGoals.map((g) => g.id))

  if (!validPeople.length && !validGoals.length) {
    return { nodes: [], stubs: [], mitigations: [], edges: [], width: 320, height: 220, focalIds: [], lanes: [] }
  }

  // Orient goal hierarchy edges parent -> child and break cycles.
  const rawGoalHier = (goalEdges || [])
    .filter((e) => e?.from_id && e?.to_id && goalIds.has(e.from_id) && goalIds.has(e.to_id) && e.from_id !== e.to_id)
    .map((e) => ({ ...e, ...orientGoalEdge(e) }))
  const acyclicGoalEdges = breakCycles(validGoals.map((g) => g.id), [...goalIds], rawGoalHier)

  const inDeg = new Map(validGoals.map((g) => [g.id, 0]))
  for (const e of acyclicGoalEdges) {
    if (!e.isBackEdge) inDeg.set(e.flowTo, (inDeg.get(e.flowTo) || 0) + 1)
  }
  const goalDepth = new Map(validGoals.map((g) => [g.id, 0]))
  for (let pass = 0; pass < validGoals.length; pass += 1) {
    let changed = false
    for (const e of acyclicGoalEdges) {
      if (e.isBackEdge) continue
      const nextD = (goalDepth.get(e.flowFrom) ?? 0) + 1
      if (nextD > (goalDepth.get(e.flowTo) ?? 0)) {
        goalDepth.set(e.flowTo, nextD)
        changed = true
      }
    }
    if (!changed) break
  }

  const lanesMap = new Map()
  const addToLane = (laneIdx, node) => {
    if (!lanesMap.has(laneIdx)) lanesMap.set(laneIdx, [])
    lanesMap.get(laneIdx).push(node)
  }

  for (const p of validPeople) {
    addToLane(0, { ...p, nodeKind: 'person', lane: 0, ...personCardSize(p) })
  }
  if (hasUnowned) {
    addToLane(0, {
      id: '__unowned__',
      title: 'Unowned',
      isUnownedGap: true,
      unowned_count: unownedList.length,
      nodeKind: 'unowned',
      lane: 0,
      w: 248,
      h: 92,
    })
  }
  for (const g of validGoals) {
    const rawDepth = goalDepth.get(g.id) ?? 0
    const laneIdx = Math.min(2, 1 + rawDepth)
    addToLane(laneIdx, { ...g, nodeKind: 'goal', lane: laneIdx, goalDepth: rawDepth, ...goalMindMapNodeSize(g, 'Balanced') })
  }

  const activeLaneIndices = [...lanesMap.keys()].sort((a, b) => a - b)
  const allEdgesRaw = []
  for (const oe of ownershipEdges || []) {
    if (oe?.from_id && oe?.to_id && peopleIds.has(oe.from_id) && goalIds.has(oe.to_id)) {
      allEdgesRaw.push({
        ...oe,
        id: String(oe.id || oe.operator_id || `${oe.from_id}:ownedBy:${oe.to_id}`),
        _key: String(oe.id || oe.operator_id || `${oe.from_id}:ownedBy:${oe.to_id}`),
        from_id: oe.from_id,
        to_id: oe.to_id,
        edge_class: 'structural',
        tone: 'cyan',
        isOwnershipEdge: true,
      })
    }
  }
  if (hasUnowned) {
    for (const gid of unownedList) {
      const key = `__unowned__:${gid}`
      allEdgesRaw.push({
        id: key,
        _key: key,
        from_id: '__unowned__',
        to_id: gid,
        predicate: 'unowned',
        display_label: 'Unowned',
        edge_class: 'structural',
        tone: 'warn',
        isUnownedEdge: true,
      })
    }
  }
  for (const ge of acyclicGoalEdges) {
    const key = edgeKeyOf(ge)
    allEdgesRaw.push({
      ...ge,
      id: key,
      _key: key,
      from_id: ge.flowFrom,
      to_id: ge.flowTo,
      edge_class: 'structural',
      tone: ge.isBackEdge ? 'warn' : 'slate',
    })
  }

  // 2-pass barycenter crossing reduction (keeping __unowned__ anchored at bottom of lane 0)
  const orderPos = () => {
    const pos = new Map()
    for (const lIdx of activeLaneIndices) {
      (lanesMap.get(lIdx) || []).forEach((n, i) => pos.set(n.id, i))
    }
    return pos
  }
  const adjUndir = new Map()
  for (const lIdx of activeLaneIndices) {
    for (const n of lanesMap.get(lIdx) || []) adjUndir.set(n.id, [])
  }
  for (const e of allEdgesRaw) {
    adjUndir.get(e.from_id)?.push(e.to_id)
    adjUndir.get(e.to_id)?.push(e.from_id)
  }
  for (let pass = 0; pass < 2; pass += 1) {
    const sweep = pass % 2 === 0 ? activeLaneIndices : [...activeLaneIndices].reverse()
    const pos = orderPos()
    for (const lIdx of sweep) {
      const arr = lanesMap.get(lIdx) || []
      arr.sort((a, b) => {
        if (a.isUnownedGap) return 1
        if (b.isUnownedGap) return -1
        if (lIdx === 2 && (a.goalDepth ?? 0) !== (b.goalDepth ?? 0)) {
          return (a.goalDepth ?? 0) - (b.goalDepth ?? 0)
        }
        const nbA = (adjUndir.get(a.id) || []).map((id) => pos.get(id)).filter((v) => typeof v === 'number')
        const nbB = (adjUndir.get(b.id) || []).map((id) => pos.get(id)).filter((v) => typeof v === 'number')
        const avgA = nbA.length ? nbA.reduce((s, v) => s + v, 0) / nbA.length : pos.get(a.id) ?? 0
        const avgB = nbB.length ? nbB.reduce((s, v) => s + v, 0) / nbB.length : pos.get(b.id) ?? 0
        if (avgA !== avgB) return avgA - avgB
        if ((a.goalDepth ?? 0) !== (b.goalDepth ?? 0)) return (a.goalDepth ?? 0) - (b.goalDepth ?? 0)
        return String(a.title || a.id).localeCompare(String(b.title || b.id))
      })
    }
  }

  const LANE_GAP = 104
  const NODE_GAP_Y = 22
  const TOP_PAD = 64
  const lanes = []
  const placedMap = new Map()
  const outNodes = []
  let xCursor = PAD
  let maxColH = 220

  for (const lIdx of activeLaneIndices) {
    const arr = lanesMap.get(lIdx) || []
    const colW = Math.max(248, ...arr.map((n) => n.w))
    const colH = arr.reduce((s, n) => s + n.h, 0) + NODE_GAP_Y * Math.max(0, arr.length - 1)
    maxColH = Math.max(maxColH, colH)
    lanes.push({
      index: lIdx,
      label: lIdx === 0 ? 'People & Teams' : lIdx === 1 ? 'Primary Goals' : 'Sub-Goals',
      x: Math.round(xCursor),
      width: colW,
    })
    let yCursor = TOP_PAD
    for (const n of arr) {
      const node = {
        ...n,
        x: Math.round(xCursor),
        y: Math.round(yCursor),
        cx: Math.round(xCursor + n.w / 2),
        cy: Math.round(yCursor + n.h / 2),
        bottom: Math.round(yCursor + n.h),
      }
      placedMap.set(node.id, node)
      outNodes.push(node)
      yCursor += node.h + NODE_GAP_Y
    }
    xCursor += colW + LANE_GAP
  }

  const routedEdges = []
  let maxArcX = 0
  for (const e of allEdgesRaw) {
    const src = placedMap.get(e.from_id)
    const tgt = placedMap.get(e.to_id)
    if (!src || !tgt) continue
    const sameOrBack = src.lane >= tgt.lane
    const x1 = sameOrBack ? src.x + src.w : src.x + src.w
    const y1 = src.y + Math.round(src.h / 2)
    const x2 = sameOrBack ? tgt.x + tgt.w : tgt.x - ARROW_GAP
    const y2 = tgt.y + Math.round(tgt.h / 2)
    let geom
    if (sameOrBack) {
      const arcX = Math.max(src.x + src.w, tgt.x + tgt.w) + 46
      maxArcX = Math.max(maxArcX, arcX)
      const d = `M ${x1} ${y1} C ${arcX} ${y1}, ${arcX} ${y2}, ${x2} ${y2}`
      geom = { d, segs: [[{ x: x1, y: y1 }, { x: arcX, y: Math.round((y1 + y2) / 2) }, { x: x2, y: y2 }]], pillX: arcX, pillY: Math.round((y1 + y2) / 2) }
    } else {
      geom = bezierH(x1, y1, x2, y2)
    }
    routedEdges.push({
      ...e,
      ...geom,
      direction: e.direction || '->',
    })
  }

  const width = Math.ceil(Math.max(xCursor - LANE_GAP + PAD, maxArcX + PAD, 360))
  const height = Math.ceil(Math.max(TOP_PAD + maxColH + PAD, 260))
  return {
    nodes: outNodes,
    stubs: [],
    mitigations: [],
    edges: routedEdges,
    width,
    height,
    focalIds: outNodes.filter((n) => n.lane <= 1).map((n) => n.id),
    lanes,
  }
}

/**
 * Reingold-Tilford bottom-up tidy Org-Chart (↓) layout for the Goal Mind Map overview.
 * Preserves all DAG/cross-links while placing nodes cleanly with stepped rounded-elbow connectors.
 */
export function layoutGoalMindMapOrg({
  goals = [],
  edges = [],
  zoomMode = 'Balanced',
} = {}) {
  const validGoals = (goals || []).filter((g) => g?.id)
  if (!validGoals.length) {
    return { nodes: [], stubs: [], mitigations: [], edges: [], width: 320, height: 220, focalIds: [] }
  }
  const goalMap = new Map(validGoals.map((g) => [g.id, { ...g, ...goalMindMapNodeSize(g, zoomMode) }]))
  const goalIds = [...goalMap.keys()]
  const goalIdSet = new Set(goalIds)

  const oriented = (edges || [])
    .filter((e) => e?.from_id && e?.to_id && goalIdSet.has(e.from_id) && goalIdSet.has(e.to_id) && e.from_id !== e.to_id)
    .map((e) => ({ ...e, ...orientGoalEdge(e) }))
  const acyclic = breakCycles(goalIds, goalIds, oriented)

  const connectedSet = new Set()
  const childrenByParent = new Map(goalIds.map((id) => [id, []]))
  const primaryParent = new Map()
  const treeEdgeKeys = new Set()

  for (const e of acyclic) {
    connectedSet.add(e.flowFrom)
    connectedSet.add(e.flowTo)
    if (e.isBackEdge) continue
    if (!primaryParent.has(e.flowTo)) {
      primaryParent.set(e.flowTo, e.flowFrom)
      childrenByParent.get(e.flowFrom).push(e.flowTo)
      treeEdgeKeys.add(edgeKeyOf(e))
    }
  }

  const connectedIds = goalIds.filter((id) => connectedSet.has(id))
  const standaloneIds = goalIds.filter((id) => !connectedSet.has(id))
  const roots = connectedIds.filter((id) => !primaryParent.has(id))
  if (connectedIds.length > 0 && roots.length === 0) roots.push(connectedIds[0])

  const SIB_GAP = 28
  const LEVEL_GAP = 64
  const subtreeWidth = new Map()
  const visitedW = new Set()
  const measureSubtree = (id) => {
    if (visitedW.has(id)) return goalMap.get(id).w
    visitedW.add(id)
    const node = goalMap.get(id)
    const kids = childrenByParent.get(id) || []
    if (!kids.length) {
      subtreeWidth.set(id, node.w)
      return node.w
    }
    const kidsW = kids.reduce((s, cid) => s + measureSubtree(cid), 0) + SIB_GAP * Math.max(0, kids.length - 1)
    const total = Math.max(node.w, kidsW)
    subtreeWidth.set(id, total)
    return total
  }
  for (const r of roots) measureSubtree(r)

  const tierHeight = new Map()
  const nodeTier = new Map()
  const markTier = (id, t, seen = new Set()) => {
    if (seen.has(id)) return
    seen.add(id)
    nodeTier.set(id, Math.max(nodeTier.get(id) ?? 0, t))
    const cur = goalMap.get(id)
    tierHeight.set(t, Math.max(tierHeight.get(t) ?? 0, cur.h))
    for (const cid of childrenByParent.get(id) || []) markTier(cid, t + 1, seen)
  }
  for (const r of roots) markTier(r, 0)

  const maxTier = nodeTier.size ? Math.max(...nodeTier.values()) : -1
  const tierY = new Map()
  let yAccum = PAD
  for (let t = 0; t <= maxTier; t += 1) {
    tierY.set(t, yAccum)
    yAccum += (tierHeight.get(t) ?? 110) + LEVEL_GAP
  }

  const placedMap = new Map()
  const outNodes = []
  const placeTree = (id, leftX, depth, seen = new Set()) => {
    if (seen.has(id)) return
    seen.add(id)
    const node = goalMap.get(id)
    const sw = subtreeWidth.get(id) ?? node.w
    const kids = (childrenByParent.get(id) || []).filter((cid) => !seen.has(cid))
    const x = Math.round(leftX + (sw - node.w) / 2)
    const y = Math.round(tierY.get(depth) ?? PAD)
    const placed = { ...node, tier: depth, x, y, cx: x + node.w / 2, bottom: y + node.h }
    placedMap.set(id, placed)
    outNodes.push(placed)

    if (kids.length) {
      const kidsTotalW = kids.reduce((s, cid) => s + (subtreeWidth.get(cid) ?? goalMap.get(cid).w), 0) + SIB_GAP * (kids.length - 1)
      let childX = leftX + (sw - kidsTotalW) / 2
      for (const cid of kids) {
        const cw = subtreeWidth.get(cid) ?? goalMap.get(cid).w
        placeTree(cid, childX, depth + 1, seen)
        childX += cw + SIB_GAP
      }
    }
  }

  const FOREST_GAP = 56
  let rootX = PAD
  for (const r of roots) {
    placeTree(r, rootX, 0)
    rootX += (subtreeWidth.get(r) ?? goalMap.get(r).w) + FOREST_GAP
  }
  const treeWidth = roots.length ? rootX - FOREST_GAP + PAD : 0
  const treeBottom = maxTier >= 0 ? yAccum - LEVEL_GAP : PAD

  // Place standalone goals in a centered grid row below the connected forest.
  let finalWidth = Math.max(treeWidth, 320)
  let standaloneBottom = treeBottom
  if (standaloneIds.length > 0) {
    const sampleW = Math.max(...standaloneIds.map((id) => goalMap.get(id).w))
    const targetW = Math.max(finalWidth, 1080)
    const cols = Math.min(4, Math.max(1, Math.floor((targetW - PAD * 2 + GAP_X) / (sampleW + GAP_X))), standaloneIds.length)
    let sy = roots.length ? treeBottom + 44 : PAD
    for (let i = 0; i < standaloneIds.length; i += cols) {
      const slice = standaloneIds.slice(i, i + cols).map((id) => goalMap.get(id))
      const rowW = slice.reduce((s, n) => s + n.w, 0) + GAP_X * Math.max(0, slice.length - 1)
      const rowH = Math.max(...slice.map((n) => n.h))
      finalWidth = Math.max(finalWidth, rowW + PAD * 2)
      let sx = Math.max(PAD, Math.round((finalWidth - rowW) / 2))
      for (const n of slice) {
        const placed = { ...n, tier: Math.max(0, maxTier + 1), x: Math.round(sx), y: Math.round(sy), cx: Math.round(sx + n.w / 2), bottom: Math.round(sy + n.h) }
        placedMap.set(placed.id, placed)
        outNodes.push(placed)
        sx += n.w + GAP_X
      }
      sy += rowH + 24
    }
    standaloneBottom = sy - 24
  }

  // Center tree forest if standalone row is wider
  if (treeWidth > 0 && finalWidth > treeWidth) {
    const dx = Math.round((finalWidth - treeWidth) / 2)
    for (const n of outNodes) {
      if (connectedSet.has(n.id)) {
        n.x += dx
        n.cx += dx
      }
    }
  }

  const routedEdges = []
  for (const e of acyclic) {
    const src = placedMap.get(e.flowFrom)
    const tgt = placedMap.get(e.flowTo)
    if (!src || !tgt) continue
    const key = edgeKeyOf(e)
    const isTree = treeEdgeKeys.has(key) && !e.isBackEdge
    const x1 = Math.round(src.x + src.w / 2)
    const y1 = src.y + src.h
    const x2 = Math.round(tgt.x + tgt.w / 2)
    const y2 = tgt.y - ARROW_GAP
    const geom = isTree
      ? elbowV(x1, y1, x2, y2, 10)
      : bezierH(
          src.x + src.w,
          Math.round(src.y + src.h / 2),
          tgt.x + tgt.w,
          Math.round(tgt.y + tgt.h / 2),
        )
    routedEdges.push({
      ...e,
      id: key,
      _key: key,
      from_id: e.flowFrom,
      to_id: e.flowTo,
      edge_class: 'structural',
      tone: e.isBackEdge ? 'warn' : 'slate',
      direction: e.direction || '->',
      ...geom,
    })
  }

  return {
    nodes: outNodes,
    stubs: [],
    mitigations: [],
    edges: routedEdges,
    width: Math.ceil(finalWidth),
    height: Math.ceil(Math.max(standaloneBottom + PAD, 240)),
    focalIds: roots.length ? roots : outNodes.slice(0, 3).map((n) => n.id),
  }
}

/**
 * Left -> Right Person Focus Mind Map:
 * Column 0: focal Person root
 * Column 1: Owned Goals, Direct Work Items, Delegated AI Agents
 * Column 2: Sub-Goals & Open Work Items under each Goal, active work under each Agent
 */
export function layoutPersonFocusMindMap({
  person = null,
  ownedGoals = [],
  directWorkItems = [],
  delegatedAgents = [],
} = {}) {
  if (!person?.id) {
    return { nodes: [], stubs: [], mitigations: [], edges: [], width: 320, height: 220, focalIds: [] }
  }
  const COL0_X = PAD
  const COL1_X = COL0_X + 276 + 92
  const COL2_X = COL1_X + 252 + 92
  const GAP_Y = 18
  const GROUP_GAP = 30

  const outNodes = []
  const routedEdges = []
  const placedById = new Map()
  const seenEdgeKeys = new Set()
  const deferredEdges = []
  let maxArcX = 0
  const col1Ids = new Set([
    person.id,
    ...(ownedGoals || []).map((g) => g?.id),
    ...(directWorkItems || []).map((w) => w?.id),
    ...(delegatedAgents || []).map((a) => a?.id),
  ].filter(Boolean))
  const leafSize = (title) => ({ w: 236, h: 68 + estimateTitleLines(title, 24) * 17 })

  let col1Y = PAD
  let col2Y = PAD
  const branchCenters = []

  const addBranch = (col1Item, children = [], edgeTone = 'cyan', edgeLabel = '') => {
    if (!col1Item?.id || placedById.has(col1Item.id)) return
    const childStartY = col2Y
    const placedChildren = []
    const childSeen = new Set()
    for (const ch of children) {
      if (!ch?.id || ch.id === person.id || ch.id === col1Item.id || childSeen.has(ch.id)) continue
      childSeen.add(ch.id)
      if (col1Ids.has(ch.id) || placedById.has(ch.id)) {
        deferredEdges.push({ from_id: col1Item.id, to_id: ch.id, isSubGoal: Boolean(ch.isSubGoal) })
        continue
      }
      const sz = ch.isSubGoal ? goalMindMapNodeSize(ch, 'Overview') : leafSize(ch.title)
      const cNode = {
        ...ch,
        x: COL2_X,
        y: Math.round(col2Y),
        w: sz.w,
        h: sz.h,
        cx: COL2_X + sz.w / 2,
        bottom: Math.round(col2Y + sz.h),
      }
      outNodes.push(cNode)
      placedById.set(cNode.id, cNode)
      placedChildren.push(cNode)
      col2Y += sz.h + GAP_Y
    }
    const childEndY = placedChildren.length ? col2Y - GAP_Y : childStartY
    const childMidY = placedChildren.length ? (childStartY + childEndY) / 2 : col1Y + col1Item.h / 2
    const y = Math.round(Math.max(col1Y, childMidY - col1Item.h / 2))
    const pNode = {
      ...col1Item,
      x: COL1_X,
      y,
      cx: COL1_X + col1Item.w / 2,
      bottom: y + col1Item.h,
    }
    outNodes.push(pNode)
    placedById.set(pNode.id, pNode)
    branchCenters.push({ node: pNode, tone: edgeTone, label: edgeLabel })

    for (const cNode of placedChildren) {
      const geom = elbowH(pNode.x + pNode.w, pNode.y + Math.round(pNode.h / 2), cNode.x - ARROW_GAP, cNode.y + Math.round(cNode.h / 2), 10)
      const key = `${pNode.id}->${cNode.id}`
      seenEdgeKeys.add(key)
      routedEdges.push({
        id: key,
        _key: key,
        from_id: pNode.id,
        to_id: cNode.id,
        predicate: cNode.isSubGoal ? 'hasPart' : 'assignedTo',
        display_label: cNode.isSubGoal ? 'Sub-goal' : 'Open work',
        edge_class: 'structural',
        tone: cNode.isSubGoal ? 'slate' : 'cyan',
        direction: '->',
        ...geom,
      })
    }
    const blockBottom = Math.max(pNode.bottom, childEndY)
    col1Y = blockBottom + GROUP_GAP
    col2Y = blockBottom + GROUP_GAP
  }

  for (const g of ownedGoals || []) {
    if (!g?.id) continue
    const kids = [
      ...((g.sub_goals || []).filter((sg) => sg?.id).map((sg) => ({ ...sg, nodeKind: 'goal', isSubGoal: true }))),
      ...((g.open_work_items || []).filter((wi) => wi?.id).map((wi) => ({ ...wi, nodeKind: 'work', isWorkLeaf: true }))),
    ]
    addBranch({ ...g, nodeKind: 'goal', isFocusGoal: true, ...goalMindMapNodeSize(g, 'Balanced') }, kids, 'cyan', 'Owns')
  }

  for (const wi of directWorkItems || []) {
    if (!wi?.id) continue
    addBranch({ ...wi, nodeKind: 'work', isDirectWork: true, ...leafSize(wi.title), w: 252 }, [], 'slate', 'Direct work')
  }

  for (const ag of delegatedAgents || []) {
    if (!ag?.id) continue
    const activeWork = (ag.active_work_items || []).filter((wi) => wi?.id).map((wi) => ({ ...wi, nodeKind: 'work', isWorkLeaf: true }))
    const sz = { w: 252, h: 74 + estimateTitleLines(ag.title, 23) * 18 }
    addBranch({ ...ag, nodeKind: 'agent', isAgentNode: true, ...sz }, activeWork, 'warn', 'Delegates to')
  }

  const rootSz = { w: 276, h: 108 + estimateTitleLines(person.title, 24) * 20 }
  const maxContentY = outNodes.length ? Math.max(...outNodes.map((n) => n.bottom)) : PAD + rootSz.h
  const rootY = Math.round(Math.max(PAD, (PAD + maxContentY - rootSz.h) / 2))
  const rootNode = {
    ...person,
    nodeKind: 'person',
    isPersonRoot: true,
    x: COL0_X,
    y: rootY,
    w: rootSz.w,
    h: rootSz.h,
    cx: COL0_X + rootSz.w / 2,
    bottom: rootY + rootSz.h,
  }
  outNodes.unshift(rootNode)
  placedById.set(rootNode.id, rootNode)

  for (const { node, tone, label } of branchCenters) {
    const geom = elbowH(rootNode.x + rootNode.w, rootNode.y + Math.round(rootNode.h / 2), node.x - ARROW_GAP, node.y + Math.round(node.h / 2), 10)
    const key = `${rootNode.id}->${node.id}`
    seenEdgeKeys.add(key)
    routedEdges.push({
      id: key,
      _key: key,
      from_id: rootNode.id,
      to_id: node.id,
      predicate: node.isAgentNode ? 'managedBy' : 'ownedBy',
      display_label: label,
      edge_class: 'structural',
      tone,
      direction: '->',
      ...geom,
    })
  }

  for (const de of deferredEdges) {
    const src = placedById.get(de.from_id)
    const tgt = placedById.get(de.to_id)
    const key = `${de.from_id}->${de.to_id}`
    if (!src || !tgt || seenEdgeKeys.has(key)) continue
    seenEdgeKeys.add(key)
    let geom
    if (src.x === tgt.x) {
      const sx = src.x + src.w
      const sy = src.y + Math.round(src.h / 2)
      const tx = tgt.x + tgt.w + ARROW_GAP
      const ty = tgt.y + Math.round(tgt.h / 2)
      const ax = Math.max(sx, tx) + 28
      maxArcX = Math.max(maxArcX, ax + 24)
      geom = {
        d: `M ${sx} ${sy} C ${ax} ${sy}, ${ax} ${ty}, ${tx} ${ty}`,
        pillX: ax + 4,
        pillY: Math.round((sy + ty) / 2),
      }
    } else {
      geom = elbowH(src.x + src.w, src.y + Math.round(src.h / 2), tgt.x - ARROW_GAP, tgt.y + Math.round(tgt.h / 2), 10)
    }
    routedEdges.push({
      id: key,
      _key: key,
      from_id: de.from_id,
      to_id: de.to_id,
      predicate: de.isSubGoal ? 'hasPart' : 'assignedTo',
      display_label: de.isSubGoal ? 'Sub-goal' : 'Open work',
      edge_class: 'structural',
      tone: de.isSubGoal ? 'slate' : 'cyan',
      direction: '->',
      ...geom,
    })
  }

  const width = Math.ceil(Math.max(...outNodes.map((n) => n.x + n.w), maxArcX, 360) + PAD)
  const height = Math.ceil(Math.max(...outNodes.map((n) => n.bottom), 240) + PAD)
  return {
    nodes: outNodes,
    stubs: [],
    mitigations: [],
    edges: routedEdges,
    width,
    height,
    focalIds: [rootNode.id],
  }
}
