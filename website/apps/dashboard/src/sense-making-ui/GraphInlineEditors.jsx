import { useEffect, useMemo, useRef, useState } from 'react'
import { sanitizeDisplayText, statusBadgeForNode } from './vocabulary.js'

const OWNER_DRAFT_KINDS = [
  { value: 'naturalPerson', label: 'Person' },
  { value: 'team', label: 'Team' },
  { value: 'role', label: 'Role' },
]

function mergeUniqueById(prev = [], next = []) {
  const seen = new Set()
  const out = []
  for (const item of [...prev, ...next]) {
    const key = item?.id ? String(item.id) : null
    if (!key) continue
    if (seen.has(key)) continue
    seen.add(key)
    out.push(item)
  }
  return out
}

export function InlineTitleEditor({
  entityId,
  title,
  canWrite = false,
  onPatchEntity = null,
  headingTag = 'h3',
  className = 'sm-node-title',
}) {
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState(title || '')
  const [busy, setBusy] = useState(false)
  const [errorMsg, setErrorMsg] = useState('')
  const inputRef = useRef(null)
  const canEdit = Boolean(canWrite && entityId && typeof onPatchEntity === 'function')
  const HeadingTag = headingTag

  useEffect(() => {
    setEditing(false)
    setDraft(title || '')
    setBusy(false)
    setErrorMsg('')
  }, [entityId])

  useEffect(() => {
    if (!editing) setDraft(title || '')
  }, [title, editing])

  useEffect(() => {
    if (!canEdit && editing) {
      setEditing(false)
      setDraft(title || '')
      setErrorMsg('')
    }
  }, [canEdit, editing, title])

  useEffect(() => {
    if (editing && canEdit && inputRef.current) {
      inputRef.current.focus()
      inputRef.current.select?.()
    }
  }, [editing, canEdit])

  async function save(ev) {
    if (ev?.preventDefault) ev.preventDefault()
    if (ev?.stopPropagation) ev.stopPropagation()
    if (!canEdit) return
    const clean = draft.trim()
    if (!clean) {
      setErrorMsg('Title cannot be empty.')
      return
    }
    if (clean === (title || '').trim()) {
      setEditing(false)
      setErrorMsg('')
      return
    }
    setBusy(true)
    setErrorMsg('')
    try {
      await onPatchEntity(entityId, { name: clean })
      setEditing(false)
    } catch (err) {
      setErrorMsg(err?.message || 'Could not update title.')
    } finally {
      setBusy(false)
    }
  }

  if (editing && canEdit) {
    return (
      <form
        className="sm-inline-edit-form"
        onSubmit={save}
        onClick={(ev) => ev.stopPropagation()}
      >
        <input
          ref={inputRef}
          type="text"
          className="sm-input sm-inline-title-input"
          aria-label="Edit entity title"
          value={draft}
          disabled={busy}
          onChange={(ev) => setDraft(ev.target.value)}
          onKeyDown={(ev) => {
            if (ev.key === 'Escape') {
              ev.stopPropagation()
              setEditing(false)
              setDraft(title || '')
              setErrorMsg('')
            }
          }}
        />
        <div className="sm-pill-group">
          <button type="submit" className="sm-btn primary sm-btn-xs" disabled={busy}>
            Save
          </button>
          <button
            type="button"
            className="sm-chip-btn sm-btn-xs"
            disabled={busy}
            onClick={(ev) => {
              ev.stopPropagation()
              setEditing(false)
              setDraft(title || '')
              setErrorMsg('')
            }}
          >
            Cancel
          </button>
        </div>
        {errorMsg && (
          <div className="sm-inline-error" role="alert">
            {errorMsg}
          </div>
        )}
      </form>
    )
  }

  return (
    <div className="sm-inline-title-row">
      <HeadingTag className={className}>{sanitizeDisplayText(title, 'Untitled')}</HeadingTag>
      {canEdit && (
        <button
          type="button"
          className="sm-pencil-btn"
          aria-label={`Edit title for ${sanitizeDisplayText(title, 'item')}`}
          title="Edit title"
          onClick={(ev) => {
            ev.stopPropagation()
            setDraft(title || '')
            setErrorMsg('')
            setEditing(true)
          }}
        >
          ✎
        </button>
      )}
    </div>
  )
}

export function InlineOwnerEditor({
  entityId,
  owners = [],
  canWrite = false,
  availablePeople = [],
  onOpenPerson = null,
  onSearch = null,
  onLinkRelation = null,
  onUnlinkRelation = null,
  compact = false,
}) {
  const [open, setOpen] = useState(false)
  const [query, setQuery] = useState('')
  const [searchHits, setSearchHits] = useState([])
  const [searchBusy, setSearchBusy] = useState(false)
  const [draftOpen, setDraftOpen] = useState(false)
  const [draftTitle, setDraftTitle] = useState('')
  const [draftKind, setDraftKind] = useState('naturalPerson')
  const [busy, setBusy] = useState(false)
  const [errorMsg, setErrorMsg] = useState('')
  const searchSeqRef = useRef(0)

  const canEdit = Boolean(
    canWrite
      && entityId
      && (typeof onLinkRelation === 'function' || typeof onUnlinkRelation === 'function'),
  )
  const ownerList = useMemo(() => (Array.isArray(owners) ? owners.filter((o) => o?.id) : []), [owners])
  const ownerIds = useMemo(() => new Set(ownerList.map((o) => String(o.id))), [ownerList])

  useEffect(() => {
    searchSeqRef.current += 1
    setOpen(false)
    setQuery('')
    setSearchHits([])
    setSearchBusy(false)
    setDraftOpen(false)
    setDraftTitle('')
    setDraftKind('naturalPerson')
    setBusy(false)
    setErrorMsg('')
  }, [entityId])

  useEffect(() => {
    if (!canEdit && open) {
      setOpen(false)
      setDraftOpen(false)
      setErrorMsg('')
    }
  }, [canEdit, open])

  useEffect(() => {
    if (!open || !canEdit || typeof onSearch !== 'function') return undefined
    const q = query.trim()
    if (!q) {
      setSearchHits([])
      setSearchBusy(false)
      return undefined
    }
    const seq = ++searchSeqRef.current
    setSearchBusy(true)
    Promise.resolve(onSearch(q, { types: 'Subject', limit: 10 }))
      .then((res) => {
        if (searchSeqRef.current !== seq) return
        const rows = Array.isArray(res?.items)
          ? res.items
          : (Array.isArray(res?.results) ? res.results : [])
        setSearchHits(rows.filter((r) => r?.id))
      })
      .catch(() => {
        if (searchSeqRef.current !== seq) return
        setSearchHits([])
      })
      .finally(() => {
        if (searchSeqRef.current === seq) setSearchBusy(false)
      })
    return () => { searchSeqRef.current += 1 }
  }, [open, query, onSearch])

  const candidates = useMemo(() => {
    const q = query.trim().toLowerCase()
    const local = (Array.isArray(availablePeople) ? availablePeople : [])
      .filter((p) => p?.id && !p.isUnownedGap && !ownerIds.has(String(p.id)))
      .filter((p) => !q || String(p.title || p.name || p.id).toLowerCase().includes(q))
    const remote = searchHits.filter((r) => r?.id && !ownerIds.has(String(r.id)))
    return mergeUniqueById(remote, local).slice(0, 8)
  }, [availablePeople, searchHits, query, ownerIds])

  async function handleRemoveOwner(ow, ev) {
    ev.stopPropagation()
    if (!canEdit || typeof onUnlinkRelation !== 'function') return
    setBusy(true)
    setErrorMsg('')
    try {
      await onUnlinkRelation({
        from_id: entityId,
        to_id: ow.id,
        predicate: ow.predicate || 'ownedBy',
        ...(ow.operator_id ? { operator_id: ow.operator_id } : {}),
      })
    } catch (err) {
      setErrorMsg(err?.message || 'Could not remove owner.')
    } finally {
      setBusy(false)
    }
  }

  async function handleAssignExisting(item, ev) {
    ev.stopPropagation()
    if (!canEdit || typeof onLinkRelation !== 'function' || !item?.id) return
    setBusy(true)
    setErrorMsg('')
    try {
      await onLinkRelation({
        from_id: entityId,
        to_id: item.id,
        predicate: 'ownedBy',
        direction: '->',
      })
      setQuery('')
      setOpen(false)
    } catch (err) {
      setErrorMsg(err?.message || 'Could not assign owner.')
    } finally {
      setBusy(false)
    }
  }

  async function handleCreateDraftOwner(ev) {
    ev.preventDefault()
    ev.stopPropagation()
    if (!canEdit) return
    const cleanTitle = draftTitle.trim()
    if (!cleanTitle) {
      setErrorMsg('Name is required.')
      return
    }
    if (typeof onLinkRelation !== 'function') return
    setBusy(true)
    setErrorMsg('')
    try {
      await onLinkRelation({
        from_id: entityId,
        predicate: 'ownedBy',
        direction: '->',
        draft_target: {
          title: cleanTitle,
          kind: draftKind,
          layer: 'Subject',
        },
      })
      setDraftTitle('')
      setDraftOpen(false)
      setOpen(false)
    } catch (err) {
      setErrorMsg(err?.message || 'Could not create and assign owner.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className={`sm-owner-row ${compact ? 'compact' : ''}`} onClick={(ev) => ev.stopPropagation()}>
      <div className="sm-owner-pills">
        {ownerList.length === 0 ? (
          <span className="sm-pill warn sm-owner-unowned">Unowned</span>
        ) : (
          ownerList.map((ow) => {
            const label = sanitizeDisplayText(ow.title || ow.name || ow.id, 'Owner')
            return typeof onOpenPerson === 'function' ? (
              <button
                key={`${ow.id}:${ow.predicate || 'ownedBy'}`}
                type="button"
                className="sm-owner-pill"
                title={`Focus ${label}`}
                onClick={(ev) => {
                  ev.stopPropagation()
                  onOpenPerson(ow.id)
                }}
              >
                {ow.is_agent ? '🤖 ' : ''}{label}
              </button>
            ) : (
              <span key={`${ow.id}:${ow.predicate || 'ownedBy'}`} className="sm-owner-pill static">
                {ow.is_agent ? '🤖 ' : ''}{label}
              </span>
            )
          })
        )}
        {canEdit && (
          <button
            type="button"
            className="sm-pencil-btn"
            aria-label="Edit owners"
            title="Edit owners"
            aria-expanded={open}
            onClick={(ev) => {
              ev.stopPropagation()
              setOpen((v) => !v)
              setErrorMsg('')
            }}
          >
            ✎
          </button>
        )}
      </div>

      {open && canEdit && (
        <div
          className="sm-owner-popover"
          role="dialog"
          aria-label="Edit owners"
          onClick={(ev) => ev.stopPropagation()}
        >
          <div className="sm-owner-popover-head">
            <span className="sm-kicker">Owners</span>
            <button
              type="button"
              className="sm-chip-btn sm-btn-xs"
              aria-label="Close owners editor"
              onClick={() => setOpen(false)}
            >
              ×
            </button>
          </div>

          {ownerList.length > 0 && (
            <div className="sm-owner-current">
              {ownerList.map((ow) => {
                const label = sanitizeDisplayText(ow.title || ow.name || ow.id, 'Owner')
                return (
                  <span key={`${ow.id}:${ow.predicate || 'ownedBy'}`} className="sm-owner-edit-chip">
                    <span>{label}</span>
                    {typeof onUnlinkRelation === 'function' && (
                      <button
                        type="button"
                        className="sm-owner-remove-btn"
                        aria-label={`Remove owner ${label}`}
                        disabled={busy}
                        onClick={(ev) => handleRemoveOwner(ow, ev)}
                      >
                        ×
                      </button>
                    )}
                  </span>
                )
              })}
            </div>
          )}

          {typeof onLinkRelation === 'function' && (
            <>
              <input
                type="text"
                className="sm-input sm-owner-search"
                aria-label="Search person, team, or role"
                placeholder="Assign person, team, or role…"
                value={query}
                disabled={busy}
                onChange={(ev) => setQuery(ev.target.value)}
              />
              {searchBusy && <div className="sm-dim" style={{ fontSize: 10.5 }}>Searching…</div>}
              {candidates.length > 0 && (
                <div className="sm-owner-candidates">
                  {candidates.map((cand) => {
                    const label = sanitizeDisplayText(cand.title || cand.name || cand.id, 'Owner')
                    return (
                      <button
                        key={cand.id}
                        type="button"
                        className="sm-owner-candidate-btn"
                        disabled={busy}
                        onClick={(ev) => handleAssignExisting(cand, ev)}
                      >
                        <span>{label}</span>
                        {cand.kind_label && <span className="sm-dim">{cand.kind_label}</span>}
                      </button>
                    )
                  })}
                </div>
              )}

              <button
                type="button"
                className="sm-chip-btn sm-btn-xs"
                onClick={() => setDraftOpen((v) => !v)}
              >
                {draftOpen ? 'Hide new draft owner' : '+ Create & assign draft'}
              </button>

              {draftOpen && (
                <form className="sm-owner-draft-form" onSubmit={handleCreateDraftOwner}>
                  <input
                    type="text"
                    className="sm-input"
                    aria-label="Draft owner name"
                    placeholder="e.g. Growth Lead"
                    value={draftTitle}
                    disabled={busy}
                    onChange={(ev) => setDraftTitle(ev.target.value)}
                  />
                  <select
                    className="sm-select"
                    aria-label="Draft owner kind"
                    value={draftKind}
                    disabled={busy}
                    onChange={(ev) => setDraftKind(ev.target.value)}
                  >
                    {OWNER_DRAFT_KINDS.map((opt) => (
                      <option key={opt.value} value={opt.value}>{opt.label}</option>
                    ))}
                  </select>
                  <button type="submit" className="sm-btn primary sm-btn-xs" disabled={busy}>
                    Create &amp; assign
                  </button>
                </form>
              )}
            </>
          )}

          {errorMsg && (
            <div className="sm-inline-error" role="alert">
              {errorMsg}
            </div>
          )}
        </div>
      )}
    </div>
  )
}

export function GoalWorkBranchPanel({
  goal,
  canWrite = false,
  availablePeople = [],
  mutationRev = 0,
  includeDrafts = false,
  onGetGoalWorkItems = null,
  onOpenPerson = null,
  onZoomGoal = null,
  onOpenEntity = null,
  onOpenHistory = null,
  onOpenConnect = null,
  onPatchEntity = null,
  onLinkRelation = null,
  onUnlinkRelation = null,
  onSearch = null,
  onPromoteEntity = null,
  onRetractEntity = null,
  onClose = null,
}) {
  const goalId = goal?.id || ''
  const [payload, setPayload] = useState(null)
  const [openItems, setOpenItems] = useState([])
  const [closedItems, setClosedItems] = useState([])
  const [openTotal, setOpenTotal] = useState(0)
  const [closedTotal, setClosedTotal] = useState(0)
  const [openHasMore, setOpenHasMore] = useState(false)
  const [closedHasMore, setClosedHasMore] = useState(false)
  const [loading, setLoading] = useState(false)
  const [loadingMoreOpen, setLoadingMoreOpen] = useState(false)
  const [loadingMoreClosed, setLoadingMoreClosed] = useState(false)
  const [confirmRetract, setConfirmRetract] = useState(false)
  const [retractBusy, setRetractBusy] = useState(false)
  const [errorMsg, setErrorMsg] = useState('')
  const reqSeqRef = useRef(0)
  const openCountRef = useRef(5)
  const closedCountRef = useRef(5)
  const lastGoalIdRef = useRef('')

  const MAX_WORK_PAGE = 100

  useEffect(() => {
    openCountRef.current = Math.max(5, openItems.length)
  }, [openItems.length])

  useEffect(() => {
    closedCountRef.current = Math.max(5, closedItems.length)
  }, [closedItems.length])

  useEffect(() => {
    if (!canWrite && confirmRetract) setConfirmRetract(false)
  }, [canWrite, confirmRetract])

  useEffect(() => {
    if (!goalId || typeof onGetGoalWorkItems !== 'function') return undefined
    const goalChanged = lastGoalIdRef.current !== goalId
    lastGoalIdRef.current = goalId
    const targetOpen = goalChanged ? 5 : Math.max(5, openCountRef.current)
    const targetClosed = goalChanged ? 5 : Math.max(5, closedCountRef.current)
    const seq = ++reqSeqRef.current
    setLoading(true)
    setLoadingMoreOpen(false)
    setLoadingMoreClosed(false)
    setErrorMsg('')
    if (goalChanged) {
      setPayload(null)
      setOpenItems([])
      setClosedItems([])
      setConfirmRetract(false)
    }

    async function loadBounded() {
      try {
        let firstRes = null
        let accOpen = []
        let accClosed = []
        let nextOpenTotal = 0
        let nextClosedTotal = 0
        let nextOpenHasMore = false
        let nextClosedHasMore = false
        let openOffset = 0
        let closedOffset = 0
        let needOpen = true
        let needClosed = true

        while ((needOpen || needClosed) && reqSeqRef.current === seq) {
          const openLimit = needOpen ? Math.min(MAX_WORK_PAGE, targetOpen - openOffset) : 1
          const closedLimit = needClosed ? Math.min(MAX_WORK_PAGE, targetClosed - closedOffset) : 1
          const res = await onGetGoalWorkItems(goalId, {
            openLimit: Math.max(1, openLimit),
            openOffset,
            closedLimit: Math.max(1, closedLimit),
            closedOffset,
            includeDrafts,
          })
          if (reqSeqRef.current !== seq) return
          if (!firstRes) firstRes = res || null
          if (needOpen) {
            const batch = Array.isArray(res?.open?.items) ? res.open.items : []
            accOpen = mergeUniqueById(accOpen, batch)
            nextOpenTotal = Number(res?.open?.total ?? accOpen.length)
            nextOpenHasMore = Boolean(res?.open?.has_more)
            openOffset += batch.length
            if (!nextOpenHasMore || batch.length === 0 || openOffset >= targetOpen) needOpen = false
          }
          if (needClosed) {
            const batch = Array.isArray(res?.closed?.items) ? res.closed.items : []
            accClosed = mergeUniqueById(accClosed, batch)
            nextClosedTotal = Number(res?.closed?.total ?? accClosed.length)
            nextClosedHasMore = Boolean(res?.closed?.has_more)
            closedOffset += batch.length
            if (!nextClosedHasMore || batch.length === 0 || closedOffset >= targetClosed) needClosed = false
          }
        }
        if (reqSeqRef.current !== seq) return
        setPayload(firstRes)
        setOpenItems(accOpen)
        setClosedItems(accClosed)
        setOpenTotal(nextOpenTotal)
        setClosedTotal(nextClosedTotal)
        setOpenHasMore(nextOpenHasMore)
        setClosedHasMore(nextClosedHasMore)
      } catch (err) {
        if (reqSeqRef.current !== seq) return
        setErrorMsg(err?.message || 'Could not load linked work items.')
      } finally {
        if (reqSeqRef.current === seq) setLoading(false)
      }
    }

    loadBounded()
    return () => {
      reqSeqRef.current += 1
      setLoadingMoreOpen(false)
      setLoadingMoreClosed(false)
    }
  }, [goalId, includeDrafts, mutationRev, onGetGoalWorkItems])

  async function handleShowMore(bucket) {
    if (!goalId || typeof onGetGoalWorkItems !== 'function') return
    const isOpen = bucket === 'open'
    const seq = reqSeqRef.current
    if (isOpen) setLoadingMoreOpen(true)
    else setLoadingMoreClosed(true)
    setErrorMsg('')
    try {
      const res = await onGetGoalWorkItems(goalId, {
        openLimit: 5,
        openOffset: isOpen ? openItems.length : 0,
        closedLimit: 5,
        closedOffset: isOpen ? 0 : closedItems.length,
        includeDrafts,
      })
      if (reqSeqRef.current !== seq) return
      if (isOpen) {
        const nextItems = Array.isArray(res?.open?.items) ? res.open.items : []
        setOpenItems((prev) => mergeUniqueById(prev, nextItems))
        setOpenTotal(Number(res?.open?.total ?? openTotal))
        setOpenHasMore(Boolean(res?.open?.has_more))
      } else {
        const nextItems = Array.isArray(res?.closed?.items) ? res.closed.items : []
        setClosedItems((prev) => mergeUniqueById(prev, nextItems))
        setClosedTotal(Number(res?.closed?.total ?? closedTotal))
        setClosedHasMore(Boolean(res?.closed?.has_more))
      }
    } catch (err) {
      if (reqSeqRef.current !== seq) return
      setErrorMsg(err?.message || 'Could not load more work items.')
    } finally {
      if (reqSeqRef.current === seq) {
        if (isOpen) setLoadingMoreOpen(false)
        else setLoadingMoreClosed(false)
      }
    }
  }

  const effectiveGoal = payload?.goal ? { ...goal, ...payload.goal } : goal
  const goalOwners = Array.isArray(payload?.owners)
    ? payload.owners
    : (Array.isArray(effectiveGoal?.owners) ? effectiveGoal.owners : [])
  const goalStatus = statusBadgeForNode(effectiveGoal)
  const remainingOpen = Math.max(0, openTotal - openItems.length)
  const remainingClosed = Math.max(0, closedTotal - closedItems.length)

  function renderWorkRow(item) {
    const st = statusBadgeForNode(item)
    return (
      <div key={item.id} className="sm-work-row">
        <div className="sm-work-row-top">
          <InlineTitleEditor
            entityId={item.id}
            title={item.title}
            canWrite={canWrite}
            onPatchEntity={onPatchEntity}
            headingTag="h4"
            className="sm-work-row-title"
          />
          <div className="sm-pill-group">
            {canWrite && typeof onOpenConnect === 'function' && (
              <button
                type="button"
                className="sm-chip-btn sm-btn-xs"
                aria-label={`Connect from ${sanitizeDisplayText(item.title, 'item')}`}
                onClick={() => onOpenConnect(item)}
              >
                +
              </button>
            )}
            {typeof onOpenEntity === 'function' && (
              <button
                type="button"
                className="sm-chip-btn sm-btn-xs"
                aria-label={`Open ${sanitizeDisplayText(item.title, 'item')}`}
                onClick={() => onOpenEntity(item.id)}
              >
                ↗
              </button>
            )}
          </div>
        </div>
        <div className="sm-work-row-meta">
          <span className={`sm-pill ${st.tone}`}>{st.label}</span>
          {item.kind_label && <span className="sm-dim">{item.kind_label}</span>}
        </div>
        <InlineOwnerEditor
          entityId={item.id}
          owners={item.owners || []}
          canWrite={canWrite}
          availablePeople={availablePeople}
          onOpenPerson={onOpenPerson}
          onSearch={onSearch}
          onLinkRelation={onLinkRelation}
          onUnlinkRelation={onUnlinkRelation}
          compact
        />
      </div>
    )
  }

  return (
    <div className="sm-goal-branch-panel" role="region" aria-label="Goal work items drill-down">
      <div className="sm-goal-branch-head">
        <div style={{ minWidth: 0, flex: 1 }}>
          <span className="sm-kicker">{effectiveGoal?.kind_label || 'Goal'}</span>
          <InlineTitleEditor
            entityId={goalId}
            title={effectiveGoal?.title}
            canWrite={canWrite}
            onPatchEntity={onPatchEntity}
            headingTag="h3"
            className="sm-card-title"
          />
        </div>
        {typeof onClose === 'function' && (
          <button
            type="button"
            className="sm-chip-btn sm-btn-xs"
            aria-label="Close goal drill-down"
            onClick={onClose}
          >
            Close
          </button>
        )}
      </div>

      <div className="sm-pill-group">
        <span className={`sm-pill ${goalStatus.tone}`}>{goalStatus.label}</span>
        <span className="sm-pill sm-work-count-pill">
          {openTotal} open · {closedTotal} done
        </span>
      </div>

      <InlineOwnerEditor
        entityId={goalId}
        owners={goalOwners}
        canWrite={canWrite}
        availablePeople={availablePeople}
        onOpenPerson={onOpenPerson}
        onSearch={onSearch}
        onLinkRelation={onLinkRelation}
        onUnlinkRelation={onUnlinkRelation}
      />

      <div className="sm-pill-group">
        {canWrite && typeof onOpenConnect === 'function' && (
          <button type="button" className="sm-btn primary sm-btn-xs" onClick={() => onOpenConnect(effectiveGoal)}>
            + Connect
          </button>
        )}
        {typeof onZoomGoal === 'function' && (
          <button type="button" className="sm-btn sm-btn-xs" onClick={() => onZoomGoal(goalId)}>
            Zoom ↗
          </button>
        )}
        {typeof onOpenHistory === 'function' && (
          <button type="button" className="sm-chip-btn sm-btn-xs" onClick={() => onOpenHistory(goalId)}>
            History
          </button>
        )}
        {canWrite && effectiveGoal?.is_draft && typeof onPromoteEntity === 'function' && (
          <button type="button" className="sm-btn primary sm-btn-xs" onClick={() => onPromoteEntity(goalId)}>
            Publish
          </button>
        )}
        {canWrite && typeof onRetractEntity === 'function' && (
          confirmRetract ? (
            <>
              <button
                type="button"
                className="sm-btn danger sm-btn-xs"
                disabled={retractBusy}
                onClick={async () => {
                  if (!canWrite) return
                  setRetractBusy(true)
                  setErrorMsg('')
                  try {
                    await onRetractEntity(goalId)
                    setConfirmRetract(false)
                  } catch (err) {
                    setErrorMsg(err?.message || 'Could not retract item.')
                  } finally {
                    setRetractBusy(false)
                  }
                }}
              >
                Confirm retract
              </button>
              <button
                type="button"
                className="sm-chip-btn sm-btn-xs"
                disabled={retractBusy}
                onClick={() => setConfirmRetract(false)}
              >
                Cancel
              </button>
            </>
          ) : (
            <button type="button" className="sm-btn danger sm-btn-xs" onClick={() => setConfirmRetract(true)}>
              Retract
            </button>
          )
        )}
      </div>

      {errorMsg && (
        <div className="sm-banner error" role="alert">
          <span>{errorMsg}</span>
        </div>
      )}

      {loading && openItems.length === 0 && closedItems.length === 0 ? (
        <div className="sm-dim" role="status">Loading linked work items…</div>
      ) : (
        <div className="sm-branch-columns">
          <section className="sm-branch-col" aria-label="Open work items">
            <div className="sm-branch-col-head">
              <span className="sm-kicker">Open work items ({openTotal})</span>
            </div>
            {openItems.length === 0 ? (
              <p className="sm-dim" style={{ margin: 0 }}>No open work items linked.</p>
            ) : (
              openItems.map(renderWorkRow)
            )}
            {openHasMore && remainingOpen > 0 && (
              <button
                type="button"
                className="sm-chip-btn sm-btn-xs"
                disabled={loadingMoreOpen}
                onClick={() => handleShowMore('open')}
              >
                {loadingMoreOpen ? 'Loading…' : `+ ${remainingOpen} more open · Show more`}
              </button>
            )}
          </section>

          <section className="sm-branch-col" aria-label="Recently closed">
            <div className="sm-branch-col-head">
              <span className="sm-kicker">Recently closed ({closedTotal})</span>
            </div>
            {closedItems.length === 0 ? (
              <p className="sm-dim" style={{ margin: 0 }}>No closed work items yet.</p>
            ) : (
              closedItems.map(renderWorkRow)
            )}
            {closedHasMore && remainingClosed > 0 && (
              <button
                type="button"
                className="sm-chip-btn sm-btn-xs"
                disabled={loadingMoreClosed}
                onClick={() => handleShowMore('closed')}
              >
                {loadingMoreClosed ? 'Loading…' : `+ ${remainingClosed} more closed · Show more`}
              </button>
            )}
          </section>
        </div>
      )}
    </div>
  )
}
