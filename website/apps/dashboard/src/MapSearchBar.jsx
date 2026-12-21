import { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react'
import { familyLabelForKey, sanitizeDisplayText } from './sense-making-ui/index.js'

const MAX_OPTION_TITLE_LEN = 48
const DEBOUNCE_MS = 160

const SERVER_GROUP_ORDER = [
  'Goals',
  'Business Model',
  'People & Teams',
  'Decisions',
  'Notes & Activity',
]

const SEARCH_GROUP_LABELS = {
  goal: 'Goals',
  goals: 'Goals',
  object: 'Business Model',
  objects: 'Business Model',
  'business model': 'Business Model',
  subject: 'People & Teams',
  subjects: 'People & Teams',
  'people & teams': 'People & Teams',
  decision: 'Decisions',
  decisions: 'Decisions',
  claim: 'Notes & Activity',
  event: 'Notes & Activity',
  claims: 'Notes & Activity',
  'claims & events': 'Notes & Activity',
  'notes & activity': 'Notes & Activity',
}

const GROUP_SINGULAR_FALLBACK = {
  Goals: 'Goal',
  'Business Model': 'Item',
  'People & Teams': 'Team',
  Decisions: 'Decision',
  'Notes & Activity': 'Note',
}

function truncateLabel(value, maxLen = MAX_OPTION_TITLE_LEN) {
  const clean = sanitizeDisplayText(String(value || '').trim(), '')
  if (!clean) return 'Untitled'
  if (clean.length <= maxLen) return clean
  return `${clean.slice(0, Math.max(1, maxLen - 1)).trimEnd()}…`
}

function resolveGroupForSearchItem(item) {
  const rawGroup = String(item?.search_group || '').trim().toLowerCase()
  if (rawGroup && SEARCH_GROUP_LABELS[rawGroup]) {
    return SEARCH_GROUP_LABELS[rawGroup]
  }
  const kind = String(item?.kind || '').toLowerCase()
  const layer = String(item?.layer || '').toLowerCase()
  if (layer === 'goal' || kind === 'goal') return 'Goals'
  if (layer === 'object' || kind === 'object') return 'Business Model'
  if (layer === 'subject' || kind === 'subject') return 'People & Teams'
  if (kind === 'decision') return 'Decisions'
  return 'Notes & Activity'
}

function hasDecisionClassMetadata(d) {
  return Boolean(
    d && (d.decision_class !== undefined || d.structured !== undefined || typeof d.option_count === 'number'),
  )
}

function isLoggedNoteDecision(d) {
  if (!d) return false
  if (d.decision_class === 'logged_note') return true
  if (d.decision_class === 'structured') return false
  if (d.structured === false) return true
  if (d.structured === true) return false
  return typeof d.option_count === 'number' && d.option_count === 0
}

function decisionBadgeLabel(d, fallback = 'Decision') {
  if (isLoggedNoteDecision(d)) return 'Logged note'
  return d?.belief_label || d?.status || fallback
}

function buildBrowseGroups({ goals, decisions, blueprintKinds, blueprintTotal }) {
  const groups = []

  const activeKinds = (Array.isArray(blueprintKinds) ? blueprintKinds : [])
    .filter((k) => Number(k?.count || 0) > 0)
    .sort((a, b) => Number(b.count || 0) - Number(a.count || 0))
  if (activeKinds.length > 0 || Number(blueprintTotal || 0) > 0) {
    const kindOptions = [
      {
        key: 'model:blueprint',
        fullTitle: `Data Model (${activeKinds.length} active concepts)`,
        badge: 'Schema',
        action: { type: 'model_blueprint' },
      },
      ...activeKinds.slice(0, 8).map((k) => {
        const label = sanitizeDisplayText(k.kind_label || k.label || k.canonical_kind || 'Concept')
        const family = familyLabelForKey(k.family)
        const slug = k.canonical_kind || k.slug
        return {
          key: `model_kind:${slug}`,
          fullTitle: label,
          badge: family,
          action: { type: 'model_kind', slug },
        }
      }),
    ]
    groups.push({ label: 'Data Model', options: kindOptions })
  }

  if (Array.isArray(goals) && goals.length > 0) {
    const goalOptions = []
    if (goals.length > 1) {
      goalOptions.push({
        key: 'goals:all',
        fullTitle: `All goals (${goals.length})`,
        badge: 'Overview',
        action: { type: 'all_goals' },
      })
    }
    for (const g of goals.slice(0, 6)) {
      const fullTitle = sanitizeDisplayText(g.title || g.id, 'Goal')
      goalOptions.push({
        key: `goal:${g.id}`,
        fullTitle,
        badge: g.kind_label || 'Goal',
        action: { type: 'goal', id: g.id },
      })
    }
    groups.push({ label: 'Goals', options: goalOptions })
  }

  if (Array.isArray(decisions) && decisions.length > 0) {
    groups.push({
      label: 'Decisions',
      options: decisions.slice(0, 6).map((d) => {
        const id = d.decision_id || d.id
        const fullTitle = sanitizeDisplayText(d.title || id, 'Decision')
        return {
          key: `decision:${id}`,
          fullTitle,
          badge: decisionBadgeLabel(d),
          action: { type: 'decision', id },
        }
      }),
    })
  }

  return groups
}

function buildSearchGroups({ query, serverItems, goals, decisions, blueprintKinds }) {
  const qLower = query.trim().toLowerCase()
  const byGroup = new Map(SERVER_GROUP_ORDER.map((g) => [g, []]))
  const seenKeys = new Set()
  const decisionById = new Map()
  for (const d of Array.isArray(decisions) ? decisions : []) {
    const did = d?.decision_id || d?.id
    if (did) decisionById.set(String(did), d)
  }

  const pushUnique = (groupName, opt) => {
    if (seenKeys.has(opt.key)) return
    seenKeys.add(opt.key)
    const bucket = byGroup.get(groupName)
    if (bucket) bucket.push(opt)
  }

  for (const item of Array.isArray(serverItems) ? serverItems : []) {
    const groupName = resolveGroupForSearchItem(item)
    const id = item.id
    if (!id) continue
    const fullTitle = sanitizeDisplayText(item.title || id, 'Item')
    const kind = String(item.kind || '').toLowerCase()
    const layer = String(item.layer || '').toLowerCase()
    const actionType =
      groupName === 'Goals' || layer === 'goal' || kind === 'goal'
        ? 'goal'
        : groupName === 'Decisions' || kind === 'decision'
          ? 'decision'
          : 'entity'
    const matchedDecision = actionType === 'decision' ? decisionById.get(String(id)) : null
    const isLoggedNote =
      actionType === 'decision'
      && (hasDecisionClassMetadata(item)
        ? isLoggedNoteDecision(item)
        : isLoggedNoteDecision(matchedDecision))
    pushUnique(groupName, {
      key: `${actionType}:${id}`,
      fullTitle,
      badge: isLoggedNote
        ? 'Logged note'
        : item.kind_label || item.canonical_kind || GROUP_SINGULAR_FALLBACK[groupName] || 'Item',
      subLabel: item.belief_label || (item.family ? familyLabelForKey(item.family) : null),
      action: {
        type: actionType,
        id,
        kind: item.kind,
        layer: item.layer,
        canonical_kind: item.canonical_kind,
      },
    })
  }

  // Merge instant local Goal/Decision matches when server search is still typing or filtered
  for (const g of Array.isArray(goals) ? goals : []) {
    const fullTitle = sanitizeDisplayText(g.title || g.id, 'Goal')
    if (fullTitle.toLowerCase().includes(qLower)) {
      pushUnique('Goals', {
        key: `goal:${g.id}`,
        fullTitle,
        badge: g.kind_label || 'Goal',
        action: { type: 'goal', id: g.id },
      })
    }
  }
  for (const d of Array.isArray(decisions) ? decisions : []) {
    const id = d.decision_id || d.id
    const fullTitle = sanitizeDisplayText(d.title || id, 'Decision')
    if (fullTitle.toLowerCase().includes(qLower)) {
      pushUnique('Decisions', {
        key: `decision:${id}`,
        fullTitle,
        badge: decisionBadgeLabel(d),
        action: { type: 'decision', id },
      })
    }
  }

  const groups = []
  for (const groupName of SERVER_GROUP_ORDER) {
    const opts = byGroup.get(groupName) || []
    if (opts.length > 0) {
      groups.push({ label: groupName, options: opts.slice(0, 8) })
    }
  }

  const matchingKinds = (Array.isArray(blueprintKinds) ? blueprintKinds : []).filter((k) => {
    const hay = `${k.kind_label || ''} ${k.label || ''} ${k.slug || ''} ${k.canonical_kind || ''} ${k.family || ''}`.toLowerCase()
    return hay.includes(qLower)
  })
  if (matchingKinds.length > 0) {
    groups.push({
      label: 'Data Model',
      options: matchingKinds.slice(0, 6).map((k) => {
        const slug = k.canonical_kind || k.slug
        return {
          key: `model_kind:${slug}`,
          fullTitle: sanitizeDisplayText(k.kind_label || k.label || slug || 'Concept'),
          badge: familyLabelForKey(k.family),
          action: { type: 'model_kind', slug },
        }
      }),
    })
  }

  return groups
}

export function MapSearchBar({
  goals = [],
  decisions = [],
  blueprintKinds = [],
  blueprintTotal = 0,
  currentFocusLabel = '',
  onSearch = null,
  onSelect = null,
}) {
  const listboxId = useId()
  const containerRef = useRef(null)
  const inputRef = useRef(null)
  const reqSeqRef = useRef(0)

  const [query, setQuery] = useState('')
  const [open, setOpen] = useState(false)
  const [activeIndex, setActiveIndex] = useState(0)
  const [searching, setSearching] = useState(false)
  const [serverItems, setServerItems] = useState([])
  const [searchError, setSearchError] = useState(null)

  const trimmedQuery = query.trim()

  useEffect(() => {
    if (!trimmedQuery) {
      reqSeqRef.current += 1
      setServerItems([])
      setSearching(false)
      setSearchError(null)
      return undefined
    }
    if (typeof onSearch !== 'function') {
      setServerItems([])
      setSearching(false)
      return undefined
    }

    const seq = ++reqSeqRef.current
    setSearching(true)
    setSearchError(null)

    const timer = setTimeout(() => {
      Promise.resolve(onSearch(trimmedQuery, { limit: 24 }))
        .then((res) => {
          if (reqSeqRef.current !== seq) return
          const items = Array.isArray(res?.items) ? res.items : Array.isArray(res) ? res : []
          setServerItems(items)
          setSearching(false)
        })
        .catch(() => {
          if (reqSeqRef.current !== seq) return
          setServerItems([])
          setSearching(false)
          setSearchError('Search temporarily unavailable — showing local items.')
        })
    }, DEBOUNCE_MS)

    return () => clearTimeout(timer)
  }, [trimmedQuery, onSearch])

  const groups = useMemo(() => {
    if (!trimmedQuery) {
      return buildBrowseGroups({ goals, decisions, blueprintKinds, blueprintTotal })
    }
    return buildSearchGroups({
      query: trimmedQuery,
      serverItems,
      goals,
      decisions,
      blueprintKinds,
    })
  }, [trimmedQuery, serverItems, goals, decisions, blueprintKinds, blueprintTotal])

  const flatOptions = useMemo(() => {
    const out = []
    for (const grp of groups) {
      for (const opt of grp.options) {
        out.push({ ...opt, group: grp.label })
      }
    }
    return out
  }, [groups])

  useEffect(() => {
    setActiveIndex(0)
  }, [trimmedQuery, flatOptions.length])

  useEffect(() => {
    function handleGlobalKey(ev) {
      if ((ev.metaKey || ev.ctrlKey) && !ev.shiftKey && !ev.altKey && ev.key.toLowerCase() === 'k') {
        ev.preventDefault()
        setOpen(true)
        inputRef.current?.focus()
        inputRef.current?.select?.()
      }
    }
    window.addEventListener('keydown', handleGlobalKey)
    return () => window.removeEventListener('keydown', handleGlobalKey)
  }, [])

  useEffect(() => {
    if (!open) return undefined
    function handleOutside(ev) {
      if (containerRef.current && !containerRef.current.contains(ev.target)) {
        setOpen(false)
      }
    }
    document.addEventListener('pointerdown', handleOutside)
    return () => document.removeEventListener('pointerdown', handleOutside)
  }, [open])

  const selectOption = useCallback(
    (opt) => {
      if (!opt?.action) return
      setOpen(false)
      setQuery('')
      setServerItems([])
      onSelect?.(opt.action, opt)
    },
    [onSelect],
  )

  const activeOpt = flatOptions[activeIndex] || null
  const activeOptionDomId = open && activeOpt ? `${listboxId}-opt-${activeIndex}` : undefined

  const handleKeyDown = (ev) => {
    if (ev.key === 'ArrowDown') {
      ev.preventDefault()
      if (!open) {
        setOpen(true)
        setActiveIndex(0)
      } else if (flatOptions.length > 0) {
        setActiveIndex((idx) => (idx + 1) % flatOptions.length)
      }
    } else if (ev.key === 'ArrowUp') {
      ev.preventDefault()
      if (!open) {
        setOpen(true)
        setActiveIndex(Math.max(0, flatOptions.length - 1))
      } else if (flatOptions.length > 0) {
        setActiveIndex((idx) => (idx - 1 + flatOptions.length) % flatOptions.length)
      }
    } else if (ev.key === 'Enter') {
      if (open && flatOptions.length > 0) {
        ev.preventDefault()
        selectOption(activeOpt || flatOptions[0])
      }
    } else if (ev.key === 'Escape') {
      if (open) {
        ev.preventDefault()
        setOpen(false)
      } else if (query) {
        ev.preventDefault()
        setQuery('')
      }
    }
  }

  const placeholderText = currentFocusLabel
    ? 'Search map…'
    : 'Search goals, work, people, decisions…'

  let flatCursor = -1

  return (
    <div ref={containerRef} className="sm-search-wrap">
      <div className="sm-search-box">
        <span className="sm-search-icon" aria-hidden="true">⌕</span>
        <input
          ref={inputRef}
          type="text"
          className="sm-search-input"
          role="combobox"
          aria-label="Search map"
          aria-expanded={open}
          aria-controls={open ? listboxId : undefined}
          aria-autocomplete="list"
          aria-activedescendant={activeOptionDomId}
          placeholder={placeholderText}
          value={query}
          onFocus={() => setOpen(true)}
          onClick={() => setOpen(true)}
          onChange={(ev) => {
            setQuery(ev.target.value)
            setOpen(true)
          }}
          onKeyDown={handleKeyDown}
        />
        {query ? (
          <button
            type="button"
            className="sm-search-clear"
            aria-label="Clear search"
            onClick={() => {
              setQuery('')
              setServerItems([])
              inputRef.current?.focus()
            }}
          >
            ×
          </button>
        ) : (
          <kbd className="sm-search-kbd" aria-hidden="true">⌘K</kbd>
        )}
      </div>

      {open && (
        <div
          id={listboxId}
          role="listbox"
          aria-label="Search map results"
          className="sm-search-popover"
        >
          {searching && (
            <div className="sm-search-status sm-dim">Searching graph…</div>
          )}
          {searchError && (
            <div className="sm-search-status sm-dim">{searchError}</div>
          )}
          {!searching && flatOptions.length === 0 && (
            <div className="sm-search-empty sm-dim">
              {trimmedQuery ? `No matches for "${trimmedQuery}".` : 'No items in this graph yet.'}
            </div>
          )}
          {groups.map((grp) => (
            <div key={grp.label} className="sm-search-group" role="group" aria-label={grp.label}>
              <div className="sm-search-group-hdr">{grp.label}</div>
              {grp.options.map((opt) => {
                flatCursor += 1
                const idx = flatCursor
                const isActive = idx === activeIndex
                const displayTitle = truncateLabel(opt.fullTitle, MAX_OPTION_TITLE_LEN)
                return (
                  <button
                    key={opt.key}
                    id={`${listboxId}-opt-${idx}`}
                    type="button"
                    role="option"
                    aria-selected={isActive}
                    className={`sm-search-opt ${isActive ? 'active' : ''}`}
                    title={opt.fullTitle}
                    onMouseEnter={() => setActiveIndex(idx)}
                    onMouseDown={(ev) => {
                      ev.preventDefault()
                    }}
                    onClick={() => selectOption(opt)}
                  >
                    <span className="sm-search-opt-title">{displayTitle}</span>
                    <span className="sm-search-opt-meta">
                      {opt.subLabel && <span className="sm-dim">{opt.subLabel}</span>}
                      {opt.badge && <span className="sm-pill">{opt.badge}</span>}
                    </span>
                  </button>
                )
              })}
            </div>
          ))}
        </div>
      )}
    </div>
  )
}
