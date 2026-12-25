import { useEffect, useRef, useState } from 'react'
import {
  CREDIBILITY_TIERS,
  DRAFT_KIND_OPTIONS,
  displayPredicateLabel,
} from './vocabulary.js'

// Mirror of the server's structural predicate set (`tortoise/relation_candidates.py`
// `_STRUCTURAL_PREDICATES`) plus its `write_path`: `/v1/relations/link` refuses
// `label`, `confidence`, and `weight` on a structural write with 422.
const STRUCTURAL_PREDICATES = new Set([
  'hasPart',
  'dependsOn',
  'ownedBy',
  'consideredIn',
  'selectedIn',
  'related',
  'serves',
  'managedBy',
])

function submitLabelForCandidate(cand) {
  if (!cand) return undefined
  const pred = cand.predicate || cand.id
  if (cand.write_path === 'operator') return pred
  if (cand.write_path === 'structural') return undefined
  return STRUCTURAL_PREDICATES.has(pred) ? undefined : pred
}

export function ConnectComposer({
  fromEntity = null,
  toEntity: initialToEntity = null,
  targetEdge = null,
  contextView = null,
  defaultPredicate = null,
  canPickOnGraph = false,
  pickModeActive = false,
  onTogglePickMode = null,
  onSearch = null,
  onFetchCandidates = null,
  onConnect = null,
  onMitigate = null,
  onClose = null,
}) {
  const isEdgeMode = Boolean(targetEdge && (targetEdge.operator_id || targetEdge.from_id))

  const [query, setQuery] = useState('')
  const [searchResults, setSearchResults] = useState([])
  const [searchBusy, setSearchBusy] = useState(false)
  const [selectedTarget, setSelectedTarget] = useState(initialToEntity)
  const [createDraftOpen, setCreateDraftOpen] = useState(false)
  const [draftTitle, setDraftTitle] = useState('')
  const [draftKind, setDraftKind] = useState('core:Project')
  const [candidatesPayload, setCandidatesPayload] = useState(null)
  const [selectedCandidateId, setSelectedCandidateId] = useState(null)
  const [showMoreRelations, setShowMoreRelations] = useState(false)
  const [flipped, setFlipped] = useState(false)
  const [suggestStatus, setSuggestStatus] = useState('idle')
  const [mitigationReason, setMitigationReason] = useState('')
  const [credibility, setCredibility] = useState('')
  const [submitBusy, setSubmitBusy] = useState(false)
  const [errorMsg, setErrorMsg] = useState('')
  const pairSeqRef = useRef(0)

  useEffect(() => {
    setSelectedTarget(initialToEntity || null)
  }, [initialToEntity])

  useEffect(() => {
    if (!isEdgeMode) return undefined
    let active = true
    setErrorMsg('')
    if (!targetEdge?.operator_id || typeof onFetchCandidates !== 'function') {
      const promptText = `Add relevance modifier for ${targetEdge.from_title || targetEdge.from_id} on ${targetEdge.to_title || targetEdge.to_id}`
      const primaryCands = [
        { id: 'decrease:moderate', charge: 'decrease', magnitude: 'moderate', display_label: 'Lowers relevance · moderate (0.625×)', write_path: 'mitigation' },
        { id: 'decrease:slight', charge: 'decrease', magnitude: 'slight', display_label: 'Lowers relevance · slight (0.8×)', write_path: 'mitigation' },
        { id: 'decrease:strong', charge: 'decrease', magnitude: 'strong', display_label: 'Lowers relevance · strong (0.5×)', write_path: 'mitigation' },
        { id: 'increase:slight', charge: 'increase', magnitude: 'slight', display_label: 'Raises relevance · slight (1.25×)', write_path: 'mitigation' },
      ]
      const extraCands = [
        { id: 'decrease:decisive', charge: 'decrease', magnitude: 'decisive', display_label: 'Lowers relevance · decisive (0.1×)', write_path: 'mitigation' },
        { id: 'increase:moderate', charge: 'increase', magnitude: 'moderate', display_label: 'Raises relevance · moderate (1.6×)', write_path: 'mitigation' },
        { id: 'increase:strong', charge: 'increase', magnitude: 'strong', display_label: 'Raises relevance · strong (2×)', write_path: 'mitigation' },
      ]
      setCandidatesPayload({
        mode: 'edge_mitigation',
        prompt: promptText,
        primary: primaryCands,
        more: extraCands,
        candidates: [...primaryCands, ...extraCands],
      })
      setSelectedCandidateId('decrease:moderate')
      return undefined
    }
    onFetchCandidates({
      from_id: targetEdge.from_id,
      to_id: targetEdge.to_id,
      target_operator_id: targetEdge.operator_id,
      suggest: false,
    })
      .then((res) => {
        if (!active || !res) return
        setCandidatesPayload(res)
        const firstId = res.suggested_id || res.primary?.[0]?.id || res.candidates?.[0]?.id || null
        setSelectedCandidateId(firstId)
      })
      .catch((err) => {
        if (!active) return
        setErrorMsg(err?.message || 'Could not load relevance options.')
      })
    return () => { active = false }
  }, [isEdgeMode, targetEdge, onFetchCandidates])

  useEffect(() => {
    if (isEdgeMode || typeof onSearch !== 'function') return undefined
    if (!query.trim()) {
      setSearchResults([])
      return undefined
    }
    let active = true
    setSearchBusy(true)
    onSearch(query.trim())
      .then((res) => {
        if (!active) return
        const rows = Array.isArray(res?.items)
          ? res.items
          : (Array.isArray(res?.results) ? res.results : [])
        setSearchResults(rows)
      })
      .catch(() => {
        if (!active) return
        setSearchResults([])
      })
      .finally(() => {
        if (active) setSearchBusy(false)
      })
    return () => { active = false }
  }, [isEdgeMode, query, onSearch])

  async function loadPairCandidates(targetObj, draftObj = null) {
    if (!fromEntity?.id || typeof onFetchCandidates !== 'function') return
    const seq = ++pairSeqRef.current
    setErrorMsg('')
    setFlipped(false)
    setShowMoreRelations(false)
    setCandidatesPayload(null)
    setSelectedCandidateId(null)
    setSuggestStatus('idle')
    const req = {
      from_id: fromEntity.id,
      to_id: targetObj?.id || undefined,
      draft_target: draftObj || undefined,
      context_view: contextView || undefined,
    }
    try {
      const det = await onFetchCandidates({ ...req, suggest: false })
      if (pairSeqRef.current !== seq) return
      setCandidatesPayload(det)
      const list = Array.isArray(det?.candidates) ? det.candidates : []
      const initialPick =
        (defaultPredicate && list.some((c) => c.id === defaultPredicate) && defaultPredicate) ||
        det?.suggested_id ||
        det?.primary?.[0]?.id ||
        list[0]?.id ||
        null
      setSelectedCandidateId(initialPick)

      if (!det?.auto_selected && list.length > 1) {
        setSuggestStatus('loading')
        try {
          const sug = await onFetchCandidates({ ...req, suggest: true })
          if (pairSeqRef.current !== seq) return
          if (sug?.suggested_id && list.some((c) => c.id === sug.suggested_id)) {
            setCandidatesPayload((prev) => ({ ...(prev || {}), suggested_id: sug.suggested_id }))
            if (!defaultPredicate) setSelectedCandidateId(sug.suggested_id)
            setSuggestStatus('ready')
          } else {
            setSuggestStatus('unavailable')
          }
        } catch {
          if (pairSeqRef.current !== seq) return
          setSuggestStatus('unavailable')
        }
      } else {
        setSuggestStatus('idle')
      }
    } catch (err) {
      if (pairSeqRef.current !== seq) return
      setErrorMsg(err?.message || 'Could not load allowed connections.')
    }
  }

  // A composer mounted with a pre-selected target (the Related-links Promote action)
  // must fetch its relationship candidates immediately instead of waiting for a search pick.
  useEffect(() => {
    if (isEdgeMode) return undefined
    if (!initialToEntity?.id || !fromEntity?.id) return undefined
    if (typeof onFetchCandidates !== 'function') return undefined
    loadPairCandidates(initialToEntity, null)
    return () => { pairSeqRef.current += 1 }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isEdgeMode, initialToEntity, fromEntity?.id, onFetchCandidates])

  function handlePickExisting(item) {
    setSelectedTarget(item)
    setCreateDraftOpen(false)
    loadPairCandidates(item, null)
  }

  function handleApplyDraftTarget(e) {
    e.preventDefault()
    if (!draftTitle.trim()) return
    const kindSpec = DRAFT_KIND_OPTIONS.find((opt) => opt.value === draftKind)
    const draftObj = { title: draftTitle.trim(), kind: draftKind, layer: kindSpec?.layer || 'Object' }
    setSelectedTarget(draftObj)
    setCreateDraftOpen(false)
    loadPairCandidates(null, draftObj)
  }

  const allCands = Array.isArray(candidatesPayload?.candidates) ? candidatesPayload.candidates : []
  const primaryCands = Array.isArray(candidatesPayload?.primary) && candidatesPayload.primary.length > 0
    ? candidatesPayload.primary
    : allCands.slice(0, 4)
  const moreCands = Array.isArray(candidatesPayload?.more)
    ? candidatesPayload.more
    : allCands.slice(4)
  const selectedCand = allCands.find((c) => c.id === selectedCandidateId) || allCands[0] || null

  async function handleSubmitNodeConnect() {
    if (!fromEntity?.id || !selectedCand || typeof onConnect !== 'function') return
    setSubmitBusy(true)
    setErrorMsg('')
    try {
      const isDraftTarget = !selectedTarget?.id && Boolean(selectedTarget?.title)
      if (isDraftTarget) {
        const draftIsSource = Boolean(selectedCand.swapped_ends) !== Boolean(flipped)
        await onConnect({
          from_id: draftIsSource ? undefined : fromEntity.id,
          to_id: draftIsSource ? fromEntity.id : undefined,
          predicate: selectedCand.predicate || selectedCand.id,
          direction: selectedCand.direction ?? undefined,
          operator: selectedCand.write_path === 'operator' ? true : undefined,
          label: submitLabelForCandidate(selectedCand),
          draft_source: draftIsSource ? selectedTarget : undefined,
          draft_target: draftIsSource ? undefined : selectedTarget,
        })
      } else {
        const baseFrom = selectedCand.effective_from_id || fromEntity.id
        const baseTo = selectedCand.effective_to_id || selectedTarget?.id || null
        const finalFrom = flipped && baseTo ? baseTo : baseFrom
        const finalTo = flipped && baseTo ? baseFrom : baseTo
        await onConnect({
          from_id: finalFrom,
          to_id: finalTo,
          predicate: selectedCand.predicate || selectedCand.id,
          direction: selectedCand.direction ?? undefined,
          operator: selectedCand.write_path === 'operator' ? true : undefined,
          label: submitLabelForCandidate(selectedCand),
        })
      }
      onClose?.()
    } catch (err) {
      setErrorMsg(err?.message || 'Could not save connection.')
    } finally {
      setSubmitBusy(false)
    }
  }

  async function handleSubmitMitigation(e) {
    e.preventDefault()
    if (!selectedCand || !mitigationReason.trim() || typeof onMitigate !== 'function') return
    const mechanism = targetEdge?.mechanism
    if (
      String(targetEdge?.direction ?? '').trim() === '-'
      || (mechanism != null && mechanism !== 'IMPL' && mechanism !== 'NAND' && mechanism !== 'coherence')
    ) {
      setErrorMsg('This relationship does not support a relevance adjustment.')
      return
    }
    const resolvedMechanism = mechanism === 'NAND'
      ? 'NAND'
      : mechanism === 'coherence'
        ? 'coherence'
        : 'IMPL'
    setSubmitBusy(true)
    setErrorMsg('')
    try {
      const payload = {
        source_id: targetEdge.from_id,
        target_id: targetEdge.to_id,
        mechanism: resolvedMechanism,
        reason: mitigationReason.trim(),
        charge: selectedCand.charge || 'decrease',
        magnitude: selectedCand.magnitude || 'moderate',
        credibility: credibility || undefined,
      }
      if (targetEdge?.operator_id) {
        payload.operator_id = targetEdge.operator_id
        if (targetEdge?.label != null) {
          payload.label = targetEdge.label
        }
      } else if (targetEdge?.label != null) {
        payload.label = targetEdge.label
      } else if (targetEdge?.predicate != null) {
        payload.label = ['IMPL', 'NAND', 'coherence'].includes(targetEdge.predicate)
          ? ''
          : targetEdge.predicate
      }
      await onMitigate(payload)
      onClose?.()
    } catch (err) {
      setErrorMsg(err?.message || 'Could not save relevance adjustment.')
    } finally {
      setSubmitBusy(false)
    }
  }

  return (
    <section className="sm-form-panel" aria-label={isEdgeMode ? 'Relevance adjustment' : 'Connect knowledge'}>
      <div className="sm-card-header">
        <div>
          <span className="sm-dim">{isEdgeMode ? 'Edge relevance' : `Connect from ${fromEntity?.title || 'item'}`}</span>
          <h3 className="sm-card-title">
            {isEdgeMode
              ? (candidatesPayload?.prompt || `Add relevance modifier for ${targetEdge.from_title || targetEdge.from_id} on ${targetEdge.to_title || targetEdge.to_id}`)
              : 'Find existing knowledge or create a draft'}
          </h3>
        </div>
        {typeof onClose === 'function' && (
          <button type="button" className="sm-chip-btn" onClick={onClose}>Close</button>
        )}
      </div>

      {errorMsg && <div className="sm-banner error" role="alert">{errorMsg}</div>}

      {!isEdgeMode && (
        <>
          <div className="sm-pill-group">
            <input
              className="sm-input"
              style={{ flex: 1, minWidth: 165 }}
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Search existing knowledge to connect..."
            />
            {canPickOnGraph && typeof onTogglePickMode === 'function' && (
              <button
                type="button"
                aria-pressed={Boolean(pickModeActive)}
                className={`sm-chip-btn ${pickModeActive ? 'active' : ''}`}
                onClick={onTogglePickMode}
                title="Pick a visible card directly on the map"
              >
                {pickModeActive ? 'Picking on map…' : 'Pick on map'}
              </button>
            )}
            <button
              type="button"
              className="sm-btn"
              onClick={() => setCreateDraftOpen((v) => !v)}
            >
              + Create new draft
            </button>
          </div>

          {searchBusy && <p className="sm-dim">Searching graph…</p>}
          {searchResults.length > 0 && (
            <div className="sm-pill-group" aria-label="Search matches">
              {searchResults.map((item) => (
                <button
                  key={item.id}
                  type="button"
                  className={`sm-chip-btn ${selectedTarget?.id === item.id ? 'active' : ''}`}
                  onClick={() => handlePickExisting(item)}
                >
                  {item.title}
                </button>
              ))}
            </div>
          )}

          {createDraftOpen && (
            <form className="sm-card" onSubmit={handleApplyDraftTarget}>
              <div className="sm-tier-grid">
                <label className="sm-field">
                  <span>Draft title</span>
                  <input
                    className="sm-input"
                    value={draftTitle}
                    onChange={(e) => setDraftTitle(e.target.value)}
                    placeholder="e.g. Deploy canary health check"
                    required
                  />
                </label>
                <label className="sm-field">
                  <span>Kind</span>
                  <select className="sm-select" value={draftKind} onChange={(e) => setDraftKind(e.target.value)}>
                    {DRAFT_KIND_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>{opt.label}</option>
                    ))}
                  </select>
                </label>
              </div>
              <div className="sm-pill-group">
                <button type="submit" className="sm-btn primary">Use draft</button>
              </div>
            </form>
          )}
        </>
      )}

      {candidatesPayload && (
        <>
          <div className="sm-pill-group" role="radiogroup" aria-label="Allowed relationships">
            {primaryCands.map((cand) => {
              const isSelected = selectedCand?.id === cand.id
              const isSuggested = candidatesPayload.suggested_id === cand.id
              return (
                <button
                  key={cand.id}
                  type="button"
                  role="radio"
                  aria-checked={isSelected}
                  className={`sm-chip-btn ${isSelected ? 'active' : ''}`}
                  onClick={() => {
                    setSelectedCandidateId(cand.id)
                    setFlipped(false)
                  }}
                >
                  {displayPredicateLabel(cand)}
                  {isSuggested ? ' ★' : ''}
                </button>
              )
            })}
            {moreCands.length > 0 && (
              <button
                type="button"
                className="sm-chip-btn"
                onClick={() => setShowMoreRelations((v) => !v)}
              >
                {showMoreRelations ? 'Hide extra' : `More relations… (${moreCands.length})`}
              </button>
            )}
          </div>

          {showMoreRelations && (
            <div className="sm-pill-group">
              {moreCands.map((cand) => {
                const isSelected = selectedCand?.id === cand.id
                return (
                  <button
                    key={cand.id}
                    type="button"
                    className={`sm-chip-btn ${isSelected ? 'active' : ''}`}
                    onClick={() => {
                      setSelectedCandidateId(cand.id)
                      setFlipped(false)
                    }}
                  >
                    {displayPredicateLabel(cand)}
                  </button>
                )
              })}
            </div>
          )}

          {suggestStatus === 'loading' && <p className="sm-dim">Checking best relationship match…</p>}
          {suggestStatus === 'unavailable' && <p className="sm-dim">Pick any option above — deterministic ontology filter applied.</p>}

          {selectedCand && (
            <div className="sm-card">
              <div className="sm-card-header">
                <span>
                  {(() => {
                    if (!flipped) return selectedCand.preview || displayPredicateLabel(selectedCand)
                    const targetIsSource = Boolean(selectedCand.swapped_ends) !== Boolean(flipped)
                    const targetTitle = selectedTarget?.title || 'Target'
                    const fromTitle = fromEntity?.title || 'Source'
                    return `${targetIsSource ? targetTitle : fromTitle} → ${targetIsSource ? fromTitle : targetTitle} (${displayPredicateLabel(selectedCand)})`
                  })()}
                </span>
                {selectedCand.flippable && !isEdgeMode && (
                  <button type="button" className="sm-chip-btn" onClick={() => setFlipped((f) => !f)}>
                    ⇄ Flip
                  </button>
                )}
              </div>

              {isEdgeMode ? (
                <form className="sm-root" onSubmit={handleSubmitMitigation}>
                  <label className="sm-field">
                    <span>Why does this adjust relevance?</span>
                    <input
                      className="sm-input"
                      value={mitigationReason}
                      onChange={(e) => setMitigationReason(e.target.value)}
                      placeholder="e.g. Regional DNS TTL adds 45s delay"
                      required
                    />
                  </label>
                  <label className="sm-field">
                    <span>Source strength</span>
                    <select className="sm-select" value={credibility} onChange={(e) => setCredibility(e.target.value)}>
                      {CREDIBILITY_TIERS.map((tier) => (
                        <option key={tier.value || 'default'} value={tier.value}>{tier.label}</option>
                      ))}
                    </select>
                  </label>
                  <button type="submit" className="sm-btn primary" disabled={submitBusy}>Save relevance adjustment</button>
                </form>
              ) : (
                <button
                  type="button"
                  className="sm-btn primary"
                  disabled={submitBusy}
                  onClick={handleSubmitNodeConnect}
                >
                  Connect
                </button>
              )}
            </div>
          )}
        </>
      )}
    </section>
  )
}
