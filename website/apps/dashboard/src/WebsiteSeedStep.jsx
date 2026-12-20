import { useEffect, useId, useRef, useState } from 'react'
import {
  SPINE_HREF,
  formatEntityBucketLabel,
  formatSeedSummary,
  seedErrorMessage,
  seedWebsite,
  validateWebsiteSeedInput,
} from './websiteSeed.js'

const MAX_VISIBLE_PREVIEW_CHIPS = 8

// #16989: optional onboarding card. Skipping hides the card and leaves the
// existing wizard (Data sources + Continue) untouched.
export function WebsiteSeedStep({
  orgId = '',
  graphId = null,
  fetchImpl = null,
  maxPages = 5,
  pollIntervalMs = undefined,
  pollTimeoutMs = undefined,
  showSkip = true,
  ctaLabel = 'Open Business Spine',
  onOpenSpine = null,
  onSeeded = null,
} = {}) {
  const titleId = useId()
  const urlId = useId()
  const extraId = useId()
  const [url, setUrl] = useState('')
  const [extraUrl, setExtraUrl] = useState('')
  const [status, setStatus] = useState('idle')
  const [error, setError] = useState('')
  const [preview, setPreview] = useState(null)
  const [skipped, setSkipped] = useState(false)
  const abortRef = useRef(null)

  useEffect(() => () => {
    abortRef.current?.abort()
  }, [])

  if (skipped) return null

  async function submit() {
    const validation = validateWebsiteSeedInput({ url, extraUrl })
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
        extraUrl,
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

  return (
    <section
      className="card website-seed"
      aria-labelledby={titleId}
    >
      <h2 id={titleId}>Start from your website</h2>
      <p className="dim website-seed-lead">
        We can read your public website and map your first products, customer
        segments, pain points, and features. This is optional.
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
            <label htmlFor={extraId}>Docs or pricing URL (optional)</label>
            <input
              id={extraId}
              className="website-seed-input"
              type="text"
              inputMode="url"
              placeholder="https://example.com/pricing"
              value={extraUrl}
              onChange={(event) => setExtraUrl(event.target.value)}
              disabled={status === 'loading'}
            />
          </div>
          {status === 'loading' && (
            <p className="dim website-seed-status" role="status">Reading your website...</p>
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
              >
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
