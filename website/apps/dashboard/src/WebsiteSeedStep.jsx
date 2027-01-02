import { useEffect, useId, useRef, useState } from 'react'
import { InlineSpinner } from './LoadingIndicator.jsx'
import {
  SPINE_HREF,
  addCustomerSegment,
  addFirstGoal,
  confirmValueProposition,
  formatEntityBucketLabel,
  formatSeedSummary,
  getProductProposal,
  getValuePropositionProposal,
  seedErrorMessage,
  seedWebsite,
  skipValueProposition,
  validateWebsiteSeedInput,
} from './websiteSeed.js'

const MAX_VISIBLE_PREVIEW_CHIPS = 8

// Offer a website import from an empty map, including when onboarding skipped it.
export function WebsiteSeedStep({
  orgId = '',
  graphId = null,
  fetchImpl = null,
  maxPages = 5,
  pollIntervalMs = undefined,
  pollTimeoutMs = undefined,
  showSkip = true,
  ctaLabel = 'Open Business Map',
  onOpenSpine = null,
  onSeeded = null,
  onValuePropositionConfirmed = null,
} = {}) {
  const titleId = useId()
  const urlId = useId()
  const vpId = useId()
  const segmentId = useId()
  const goalId = useId()
  const [url, setUrl] = useState('')
  const [status, setStatus] = useState('idle')
  const [error, setError] = useState('')
  const [preview, setPreview] = useState(null)
  const [skipped, setSkipped] = useState(false)
  const [vpDraft, setVpDraft] = useState('')
  const [vpState, setVpState] = useState('pending')
  const [vpPending, setVpPending] = useState('')
  const [vpError, setVpError] = useState('')
  const [customerSegment, setCustomerSegment] = useState('')
  const [firstGoal, setFirstGoal] = useState('')
  const [detailsState, setDetailsState] = useState('idle')
  const [detailsError, setDetailsError] = useState('')
  const [savedDetails, setSavedDetails] = useState({ segment: false, goal: false })
  const abortRef = useRef(null)

  useEffect(() => () => {
    abortRef.current?.abort()
  }, [])

  if (skipped) return null

  async function submit() {
    const validation = validateWebsiteSeedInput({ url })
    if (validation) {
      setError(validation)
      setStatus('error')
      return
    }
    abortRef.current?.abort()
    const controller = new AbortController()
    abortRef.current = controller
    setStatus('loading')
    setError('')
    try {
      const result = await seedWebsite({
        url,
        maxPages,
        orgId,
        graphId,
        fetchImpl,
        pollIntervalMs,
        pollTimeoutMs,
        signal: controller.signal,
      })
      if (controller.signal.aborted) return
      setPreview(result)
      setStatus('done')
      const nextVp = getValuePropositionProposal(result)
      setVpDraft(nextVp?.text || '')
      setVpState('pending')
      setVpPending('')
      setVpError('')
      setCustomerSegment('')
      setFirstGoal('')
      setDetailsState('idle')
      setDetailsError('')
      setSavedDetails({ segment: false, goal: false })
      if (typeof onSeeded === 'function') onSeeded(result)
    } catch (err) {
      if (controller.signal.aborted) return
      setError(seedErrorMessage(err))
      setStatus('error')
    } finally {
      if (abortRef.current === controller) abortRef.current = null
    }
  }

  const previewEntities = Array.isArray(preview?.entities) ? preview.entities : []
  const visiblePreviewEntities = previewEntities.slice(0, MAX_VISIBLE_PREVIEW_CHIPS)
  const extraEntityCount = Math.max(0, previewEntities.length - visiblePreviewEntities.length)
  const previewWarnings = Array.isArray(preview?.warnings)
    ? preview.warnings.map((w) => String(w || '').trim()).filter(Boolean)
    : []
  const productProposal = getProductProposal(preview)
  const vpProposal = getValuePropositionProposal(preview)
  const linkFromId =
    productProposal?.id ||
    preview?.anchors?.website?.id ||
    preview?.anchors?.organization?.id ||
    ''

  async function confirmVp() {
    if (!vpProposal || vpState === 'saving' || vpState === 'confirmed') return
    const text = vpDraft.trim()
    if (!text) {
      setVpError('Write a value proposition first.')
      return
    }
    setVpState('saving')
    setVpPending('confirm')
    setVpError('')
    try {
      const saved = await confirmValueProposition({
        proposal: vpProposal,
        text,
        productId: productProposal?.id || '',
        fromId: linkFromId,
        orgId,
        graphId,
        fetchImpl,
      })
      setVpState('confirmed')
      setVpPending('')
      if (typeof onValuePropositionConfirmed === 'function') onValuePropositionConfirmed(saved)
    } catch (err) {
      setVpError(err?.message || 'Could not add that value proposition. Try again.')
      setVpState('pending')
      setVpPending('')
    }
  }

  async function skipVp() {
    if (!vpProposal || vpState === 'saving') return
    setVpState('saving')
    setVpPending('skip')
    setVpError('')
    try {
      await skipValueProposition({ proposal: vpProposal, orgId, graphId, fetchImpl })
      setVpState('skipped')
      setVpPending('')
    } catch (err) {
      setVpError(err?.message || 'Could not skip that proposal. Try again.')
      setVpState('pending')
      setVpPending('')
    }
  }

  async function saveCustomerDetails() {
    const segment = customerSegment.trim()
    const goal = firstGoal.trim()
    const pending = []
    if (segment && !savedDetails.segment) {
      pending.push([
        'segment',
        () =>
          addCustomerSegment({
            name: segment,
            productId: productProposal?.id || '',
            fromId: linkFromId,
            orgId,
            graphId,
            fetchImpl,
          }),
      ])
    }
    if (goal && !savedDetails.goal) {
      pending.push([
        'goal',
        () => addFirstGoal({ title: goal, orgId, graphId, fetchImpl }),
      ])
    }
    if (!pending.length || detailsState === 'saving') return
    setDetailsState('saving')
    setDetailsError('')
    const nextSaved = { ...savedDetails }
    try {
      for (const [key, run] of pending) {
        await run()
        nextSaved[key] = true
        setSavedDetails({ ...nextSaved })
      }
      setDetailsState('saved')
    } catch (err) {
      setDetailsError(err?.message || 'Could not save those details. Try again.')
      setDetailsState('error')
    }
  }

  const segmentDirty = Boolean(customerSegment.trim()) && !savedDetails.segment
  const goalDirty = Boolean(firstGoal.trim()) && !savedDetails.goal
  const detailsPending = segmentDirty || goalDirty

  return (
    <section
      className="card website-seed"
      aria-labelledby={titleId}
    >
      <h2 id={titleId}>Start from your website</h2>
      <p className="dim website-seed-lead">
        Read your website to start your business map.
      </p>
      {status === 'done' && preview ? (
        <div className="website-seed-preview">
          <p role="status">{formatSeedSummary(preview.counts)}</p>
          {Array.isArray(preview.seeded_pages) && preview.seeded_pages.length > 0 && (
            <p className="dim small">
              Read {preview.seeded_pages.length}{' '}
              {preview.seeded_pages.length === 1 ? 'page' : 'pages'} from your site.
            </p>
          )}
          {visiblePreviewEntities.length > 0 && (
            <ul className="website-seed-chips" aria-label="Mapped items preview">
              {visiblePreviewEntities.map((entity, idx) => (
                <li
                  key={entity.id || `${entity.name || 'item'}-${idx}`}
                  className="website-seed-chip"
                >
                  <span className="website-seed-chip-kind">
                    {formatEntityBucketLabel(entity.bucket, entity.kind)}
                  </span>
                  <span className="website-seed-chip-name">
                    {entity.name || entity.title || 'Untitled'}
                  </span>
                </li>
              ))}
              {extraEntityCount > 0 && (
                <li className="website-seed-chip website-seed-chip-more">
                  +{extraEntityCount} more
                </li>
              )}
            </ul>
          )}
          {previewWarnings.length > 0 && (
            <ul className="website-seed-warnings" role="note" aria-label="Website read notes">
              {previewWarnings.map((warning, idx) => (
                <li key={`${idx}-${warning.slice(0, 24)}`}>{warning}</li>
              ))}
            </ul>
          )}
          {productProposal && (
            <div className="website-seed-proposal" aria-label="Product proposal">
              <p className="dim small">Product</p>
              <p className="website-seed-proposal-name">{productProposal.name}</p>
            </div>
          )}
          {vpProposal && vpState !== 'skipped' && (
            <section className="website-seed-proposal" aria-label="Value proposition proposal" aria-busy={vpState === 'saving'}>
              <label htmlFor={vpId}>Value proposition</label>
              <textarea
                id={vpId}
                className="website-seed-input"
                rows={3}
                value={vpDraft}
                onChange={(event) => setVpDraft(event.target.value)}
                disabled={vpState === 'saving' || vpState === 'confirmed'}
              />
              {vpProposal.quote && (
                <blockquote className="website-seed-quote">
                  <p>{vpProposal.quote}</p>
                  {vpProposal.source_url && <cite>{vpProposal.source_url}</cite>}
                </blockquote>
              )}
              {vpState === 'confirmed' ? (
                <p role="status">Added to your map.</p>
              ) : (
                <div className="wizard-nav-actions website-seed-actions">
                  <button
                    type="button"
                    className="btn-primary"
                    onClick={confirmVp}
                    disabled={vpState === 'saving'}
                    aria-busy={vpState === 'saving' && vpPending === 'confirm'}
                  >
                    {vpState === 'saving' && vpPending === 'confirm' && <InlineSpinner />}
                    Confirm
                  </button>
                  <button
                    type="button"
                    className="ghost"
                    onClick={skipVp}
                    disabled={vpState === 'saving'}
                    aria-busy={vpState === 'saving' && vpPending === 'skip'}
                  >
                    {vpState === 'saving' && vpPending === 'skip' && <InlineSpinner />}
                    Skip (don&apos;t add)
                  </button>
                </div>
              )}
              {vpError && <p className="error" role="alert">{vpError}</p>}
            </section>
          )}
          <section className="website-seed-details" aria-label="Customer and first goal" aria-busy={detailsState === 'saving'}>
            <h3>Tell us who you serve</h3>
            <div className="website-seed-fields">
              <label htmlFor={segmentId}>Customer segment</label>
              <input
                id={segmentId}
                className="website-seed-input"
                type="text"
                placeholder="Who is your main customer?"
                value={customerSegment}
                onChange={(event) => {
                  setCustomerSegment(event.target.value)
                  setSavedDetails((prev) => ({ ...prev, segment: false }))
                  setDetailsState('idle')
                }}
                disabled={detailsState === 'saving'}
              />
              <label htmlFor={goalId}>First goal</label>
              <input
                id={goalId}
                className="website-seed-input"
                type="text"
                placeholder="What do you want to achieve first?"
                value={firstGoal}
                onChange={(event) => {
                  setFirstGoal(event.target.value)
                  setSavedDetails((prev) => ({ ...prev, goal: false }))
                  setDetailsState('idle')
                }}
                disabled={detailsState === 'saving'}
              />
            </div>
            <div className="wizard-nav-actions website-seed-actions">
              <button
                type="button"
                className="ghost"
                onClick={saveCustomerDetails}
                disabled={detailsState === 'saving' || !detailsPending}
                aria-busy={detailsState === 'saving'}
              >
                {detailsState === 'saving' && <InlineSpinner />}
                Add to my map
              </button>
            </div>
            {detailsState === 'saved' && <p role="status">Saved to your map.</p>}
            {detailsState === 'error' && detailsError && (
              <p className="error" role="alert">{detailsError}</p>
            )}
          </section>
          <div className="wizard-nav-actions website-seed-actions">
            <a
              className="btn-primary"
              href={SPINE_HREF}
              onClick={(event) => {
                if (typeof onOpenSpine === 'function') {
                  event.preventDefault()
                  onOpenSpine(preview)
                }
              }}
            >
              {ctaLabel}
            </a>
          </div>
        </div>
      ) : (
        <form
          className="website-seed-form"
          aria-busy={status === 'loading'}
          onSubmit={(event) => {
            event.preventDefault()
            if (status !== 'loading') submit()
          }}
        >
          <div className="website-seed-fields">
            <label htmlFor={urlId}>Website URL</label>
            <input
              id={urlId}
              className="website-seed-input"
              type="text"
              inputMode="url"
              placeholder="https://example.com"
              value={url}
              onChange={(event) => setUrl(event.target.value)}
              disabled={status === 'loading'}
            />
          </div>
          {status === 'loading' && (
            <p className="dim website-seed-status" role="status"><InlineSpinner />Reading your website...</p>
          )}
          {status === 'error' && (
            <p className="error website-seed-status" role="alert">{error}</p>
          )}
          <div className="wizard-nav-actions website-seed-actions">
            {status === 'error' ? (
              <button type="submit" className="btn-primary">
                Retry
              </button>
            ) : (
              <button
                type="submit"
                className="btn-primary"
                disabled={status === 'loading'}
                aria-busy={status === 'loading'}
              >
                {status === 'loading' && <InlineSpinner />}
                Map my website
              </button>
            )}
            {showSkip && (
              <button
                type="button"
                className="ghost"
                onClick={() => setSkipped(true)}
                disabled={status === 'loading'}
              >
                Skip for now
              </button>
            )}
          </div>
        </form>
      )}
    </section>
  )
}
