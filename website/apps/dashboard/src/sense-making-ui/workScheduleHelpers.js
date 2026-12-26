const DAY_MS = 24 * 60 * 60 * 1000
const ASCII_TRIM_RE = /^[ \t\r\n]+|[ \t\r\n]+$/g
const DATE_ONLY_RE = /^([0-9]{4})-([0-9]{2})-([0-9]{2})$/
const ISO_TEMPORAL_RE = /^([0-9]{4})-([0-9]{2})-([0-9]{2})(?:[Tt ]([0-9]{2}):([0-9]{2})(?::([0-9]{2})(?:\.([0-9]{1,9}))?)?(Z|z|([+-])([0-9]{2}):?([0-9]{2}))?)?$/
const MONTH_NAMES = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']

function trimAsciiWhitespace(raw) {
  return raw.replace(ASCII_TRIM_RE, '')
}

function utcMsForParts(year, month, day, hour, minute, second, ms) {
  if (year < 1 || year > 9999 || month < 1 || month > 12 || day < 1 || day > 31) {
    return null
  }
  const d = new Date(0)
  d.setUTCFullYear(year, month - 1, day)
  d.setUTCHours(hour, minute, second, ms)
  if (
    d.getUTCFullYear() !== year ||
    d.getUTCMonth() !== month - 1 ||
    d.getUTCDate() !== day
  ) {
    return null
  }
  return d.getTime()
}

export function parseIsoDayMs(raw, { isEnd = false } = {}) {
  if (typeof raw !== 'string') return null
  const trimmed = trimAsciiWhitespace(raw)
  if (!trimmed) return null
  const m = ISO_TEMPORAL_RE.exec(trimmed)
  if (!m) return null
  const year = Number(m[1])
  const month = Number(m[2])
  const day = Number(m[3])
  if (m[4] === undefined) {
    return utcMsForParts(
      year,
      month,
      day,
      isEnd ? 23 : 0,
      isEnd ? 59 : 0,
      isEnd ? 59 : 0,
      isEnd ? 999 : 0,
    )
  }
  const hour = Number(m[4])
  const minute = Number(m[5])
  const second = m[6] !== undefined ? Number(m[6]) : 0
  if (hour < 0 || hour > 23 || minute < 0 || minute > 59 || second < 0 || second > 59) {
    return null
  }
  const fracMs = m[7] !== undefined ? Number(m[7].slice(0, 3).padEnd(3, '0')) : 0
  const baseMs = utcMsForParts(year, month, day, hour, minute, second, fracMs)
  if (baseMs === null) return null
  const tzToken = m[8]
  if (tzToken === undefined || tzToken === 'Z' || tzToken === 'z') {
    return baseMs
  }
  const sign = m[9] === '+' ? 1 : -1
  const tzH = Number(m[10])
  const tzM = Number(m[11])
  if (tzH < 0 || tzH > 23 || tzM < 0 || tzM > 59) {
    return null
  }
  const utcMs = baseMs - sign * (tzH * 60 + tzM) * 60_000
  const utcYear = new Date(utcMs).getUTCFullYear()
  if (utcYear < 1 || utcYear > 9999) {
    return null
  }
  return utcMs
}

export function toDateInputValue(raw) {
  if (typeof raw !== 'string') return ''
  const trimmed = trimAsciiWhitespace(raw)
  if (!trimmed) return ''
  const m = DATE_ONLY_RE.exec(trimmed)
  if (m) {
    return parseIsoDayMs(trimmed, { isEnd: false }) !== null ? trimmed : ''
  }
  const ms = parseIsoDayMs(trimmed, { isEnd: false })
  if (ms === null) return ''
  const d = new Date(ms)
  const y = String(d.getUTCFullYear()).padStart(4, '0')
  const mo = String(d.getUTCMonth() + 1).padStart(2, '0')
  const day = String(d.getUTCDate()).padStart(2, '0')
  return `${y}-${mo}-${day}`
}

export function formatShortDate(raw, { includeYear = false } = {}) {
  const ms = parseIsoDayMs(raw, { isEnd: false })
  if (ms === null) return ''
  const d = new Date(ms)
  const label = `${MONTH_NAMES[d.getUTCMonth()]} ${d.getUTCDate()}`
  if (!includeYear) return label
  const year = String(d.getUTCFullYear()).padStart(4, '0')
  return `${label}, ${year}`
}

export function formatScheduleWindow(schedule) {
  if (!schedule || typeof schedule !== 'object') return ''
  const fromIso = toDateInputValue(schedule.valid_from)
  const toIso = toDateInputValue(schedule.valid_to)
  if (fromIso && toIso) {
    if (fromIso === toIso) return formatShortDate(fromIso)
    const crossYear = fromIso.slice(0, 4) !== toIso.slice(0, 4)
    return `${formatShortDate(fromIso, { includeYear: crossYear })} – ${formatShortDate(toIso, { includeYear: crossYear })}`
  }
  if (fromIso) return `Starts ${formatShortDate(fromIso)}`
  if (toIso) return `Due ${formatShortDate(toIso)}`
  return ''
}

export function scheduleSourceLabel(source) {
  if (source === 'cycle_inherited') return 'Inherited from planning cycle'
  if (source === 'explicit') return 'Explicit dates'
  return 'Unscheduled'
}

export function nodeBranchKey(id, layer = null) {
  const safeId = String(id || '')
  const safeLayer = typeof layer === 'string' && layer.trim() ? layer.trim() : ''
  return safeLayer ? `${safeLayer}:${safeId}` : safeId
}

export function formatWorkProgress(workProgress) {
  if (!workProgress || typeof workProgress !== 'object') return null
  const done = Number(workProgress.done || 0)
  const total = Number(workProgress.total || 0)
  if (total <= 0) return null
  const pct = Math.max(0, Math.min(100, Math.round((done / total) * 100)))
  return { done, total, pct, label: `${done}/${total} done` }
}

export function isGoalEntity(node) {
  const kind = String(node?.canonical_kind || node?.kind || '').toLowerCase()
  return kind === 'goal' || kind === 'core:goal' || kind.endsWith(':goal')
}

export function computeTimelineBounds(items = [], cycles = [], nowMs = Date.now()) {
  let minMs = Infinity
  let maxMs = -Infinity

  const consider = (rawFrom, rawTo) => {
    const s = parseIsoDayMs(rawFrom, { isEnd: false })
    const e = parseIsoDayMs(rawTo, { isEnd: true })
    if (s !== null && e !== null && s > e) return
    if (s !== null) {
      if (s < minMs) minMs = s
      if (s > maxMs) maxMs = s
    }
    if (e !== null) {
      if (e < minMs) minMs = e
      if (e > maxMs) maxMs = e
    }
  }

  for (const item of items) {
    consider(item?.schedule?.valid_from, item?.schedule?.valid_to)
  }
  for (const cyc of cycles) {
    consider(cyc?.valid_from, cyc?.valid_to)
  }

  if (!Number.isFinite(minMs) || !Number.isFinite(maxMs)) {
    const safeNowMs = Number.isFinite(nowMs) ? nowMs : Date.now()
    const start = safeNowMs - 7 * DAY_MS
    const end = safeNowMs + 28 * DAY_MS
    return { startMs: start, endMs: end, spanMs: end - start }
  }

  if (maxMs - minMs < 14 * DAY_MS) {
    const pad = Math.ceil((14 * DAY_MS - (maxMs - minMs)) / 2)
    minMs -= pad
    maxMs += pad
  }

  const margin = Math.max(2 * DAY_MS, Math.round((maxMs - minMs) * 0.05))
  const startMs = minMs - margin
  const endMs = maxMs + margin
  return { startMs, endMs, spanMs: Math.max(DAY_MS, endMs - startMs) }
}

function utcStartOfDayMs(year, monthIndex, day) {
  const d = new Date(0)
  d.setUTCFullYear(year, monthIndex, day)
  d.setUTCHours(0, 0, 0, 0)
  return d.getTime()
}

export function buildTimelineTicks(startMs, endMs, maxTicks = 6) {
  const spanMs = Math.max(DAY_MS, endMs - startMs)
  const ticks = []
  const spanDays = spanMs / DAY_MS

  if (spanDays <= 45) {
    const stepDays = Math.max(1, Math.ceil(spanDays / Math.max(2, maxTicks)))
    const startDate = new Date(startMs)
    let cursor = utcStartOfDayMs(startDate.getUTCFullYear(), startDate.getUTCMonth(), startDate.getUTCDate())
    while (cursor <= endMs) {
      if (cursor >= startMs) {
        const d = new Date(cursor)
        ticks.push({
          ms: cursor,
          pct: ((cursor - startMs) / spanMs) * 100,
          label: `${MONTH_NAMES[d.getUTCMonth()]} ${d.getUTCDate()}`,
        })
      }
      cursor += stepDays * DAY_MS
    }
    return ticks
  }

  const startDate = new Date(startMs)
  let year = startDate.getUTCFullYear()
  let month = startDate.getUTCMonth()
  const monthStep = spanDays > 420 ? 3 : spanDays > 210 ? 2 : 1

  let guard = 0
  while (guard < 48) {
    guard += 1
    const ms = utcStartOfDayMs(year, month, 1)
    if (ms > endMs) break
    if (ms >= startMs) {
      const yearLabel = year < 1000 ? String(year).padStart(4, '0') : String(year)
      const shortYearLabel = year < 1000 ? String(year).padStart(4, '0') : String(year).slice(-2)
      const label = monthStep >= 3
        ? `Q${Math.floor(month / 3) + 1} ${yearLabel}`
        : `${MONTH_NAMES[month]} ${shortYearLabel}`
      ticks.push({
        ms,
        pct: ((ms - startMs) / spanMs) * 100,
        label,
      })
    }
    month += monthStep
    while (month >= 12) {
      month -= 12
      year += 1
    }
  }
  return ticks
}

export function barGeometryForSchedule(schedule, startMs, endMs, trackWidth) {
  if (
    !Number.isFinite(trackWidth) ||
    trackWidth <= 0 ||
    !Number.isFinite(startMs) ||
    !Number.isFinite(endMs) ||
    endMs <= startMs
  ) {
    return null
  }
  const spanMs = Math.max(DAY_MS, endMs - startMs)
  const rawStart = parseIsoDayMs(schedule?.valid_from, { isEnd: false })
  const rawEnd = parseIsoDayMs(schedule?.valid_to, { isEnd: true })
  if (rawStart === null && rawEnd === null) return null
  if (rawStart !== null && rawEnd !== null && rawStart > rawEnd) return null

  const clampX = (ms) => Math.max(0, Math.min(trackWidth, ((ms - startMs) / spanMs) * trackWidth))
  if (rawStart !== null && rawEnd !== null) {
    const x1 = clampX(rawStart)
    const x2 = clampX(rawEnd)
    const minBarWidth = Math.min(14, trackWidth)
    const width = Math.min(trackWidth, Math.max(minBarWidth, x2 - x1))
    const cappedLeft = Math.max(0, Math.min(x1, trackWidth - width))
    return {
      isMilestone: false,
      xStart: cappedLeft,
      xEnd: cappedLeft + width,
      width,
      leftPct: (cappedLeft / trackWidth) * 100,
      widthPct: (width / trackWidth) * 100,
    }
  }

  const singleMs = rawStart !== null ? rawStart : rawEnd
  const x = clampX(singleMs)
  return {
    isMilestone: true,
    milestoneKind: rawStart !== null ? 'start' : 'end',
    xStart: x,
    xEnd: x,
    width: Math.min(14, trackWidth),
    leftPct: (x / trackWidth) * 100,
    widthPct: 0,
  }
}

export function groupTimelineItems(items = [], groupBy = 'goal') {
  const fallbackLabel = groupBy === 'owner'
    ? 'Unassigned / No owner'
    : groupBy === 'feature'
      ? 'Not linked to any Feature'
      : 'Not linked to any Goal'
  const buckets = new Map()
  const fallbackKey = '__unassigned__'

  for (const item of items) {
    const primary = Array.isArray(item?.parent_groups) && item.parent_groups.length > 0
      ? item.parent_groups[0]
      : null
    const key = primary?.id ? String(primary.id) : fallbackKey
    if (!buckets.has(key)) {
      buckets.set(key, {
        key,
        id: primary?.id || null,
        title: primary?.title || fallbackLabel,
        isAgent: Boolean(primary?.is_agent),
        measurementStatus: primary?.measurement_status || null,
        isFallback: key === fallbackKey,
        items: [],
      })
    }
    buckets.get(key).items.push(item)
  }

  const groups = [...buckets.values()]
  groups.sort((a, b) => {
    if (a.isFallback !== b.isFallback) return a.isFallback ? 1 : -1
    return a.title.toLowerCase().localeCompare(b.title.toLowerCase())
  })
  return groups
}

export function computeDependencyPath(x1, y1, x2, y2) {
  if (x2 >= x1 + 16) {
    const dx = Math.max(24, Math.min(84, (x2 - x1) * 0.5))
    return `M ${x1.toFixed(1)} ${y1.toFixed(1)} C ${(x1 + dx).toFixed(1)} ${y1.toFixed(1)}, ${(x2 - dx).toFixed(1)} ${y2.toFixed(1)}, ${x2.toFixed(1)} ${y2.toFixed(1)}`
  }
  const midY = (y1 + y2) / 2
  const outX = Math.max(x1 + 18, x2 + 18)
  const inX = Math.max(4, x2 - 18)
  return `M ${x1.toFixed(1)} ${y1.toFixed(1)} C ${outX.toFixed(1)} ${y1.toFixed(1)}, ${outX.toFixed(1)} ${midY.toFixed(1)}, ${((x1 + x2) / 2).toFixed(1)} ${midY.toFixed(1)} C ${inX.toFixed(1)} ${midY.toFixed(1)}, ${inX.toFixed(1)} ${y2.toFixed(1)}, ${x2.toFixed(1)} ${y2.toFixed(1)}`
}
