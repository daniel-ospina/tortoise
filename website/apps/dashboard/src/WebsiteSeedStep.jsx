import { useEffect, useRef, useState } from 'react'
import {
  SPINE_HREF,
  formatSeedSummary,
  seedErrorMessage,
  seedWebsite,
  validateWebsiteSeedInput,
} from './websiteSeed.js'

// #16989: optional onboarding card. Skipping hides the card and leaves the
// existing wizard (Data sources + Continue) untouched.
export function WebsiteSeedStep({
  orgId = '',
  graphId = null,
  fetchImpl = null,
  maxPages = 5,
  pollIntervalMs = undefined,
  pollTimeoutMs = undefined,
  onOpenSpine = null,
} = {}) {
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
    } catch (err) {
      if (controller.signal.aborted) return
      setError(seedErrorMessage(err))
      setStatus('error')
    } finally {
      if (abortRef.current === controller) abortRef.current = null
    }
  }

  return (
    <section
      className="card website-seed"
      aria-labelledby="website-seed-title"
      style={{ marginBottom: '1rem' }}
    >
      <h2 id="website-seed-title">Start from your website</h2>
      <p className="dim" style={{ lineHeight: 1.6 }}>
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
          <div className="wizard-nav-actions">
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
              Open Business Spine
            </a>
          </div>
        </div>
      ) : (
        <>
          <div style={{ display: 'flex', flexDirection: 'column', gap: '0.35rem' }}>
            <label htmlFor="website-seed-url">Website URL</label>
            <input
              id="website-seed-url"
              type="text"
              inputMode="url"
              placeholder="https://example.com"
              value={url}
              onChange={(event) => setUrl(event.target.value)}
              disabled={status === 'loading'}
            />
            <label htmlFor="website-seed-extra">Docs or pricing URL (optional)</label>
            <input
              id="website-seed-extra"
              type="text"
              inputMode="url"
              placeholder="https://example.com/pricing"
              value={extraUrl}
              onChange={(event) => setExtraUrl(event.target.value)}
              disabled={status === 'loading'}
            />
          </div>
          {status === 'loading' && (
            <p className="dim" role="status">Reading your website...</p>
          )}
          {status === 'error' && (
            <p className="error" role="alert">{error}</p>
          )}
          <div className="wizard-nav-actions">
            {status === 'error' ? (
              <button type="button" className="btn-primary" onClick={submit}>
                Retry
              </button>
            ) : (
              <button
                type="button"
                className="btn-primary"
                onClick={submit}
                disabled={status === 'loading'}
              >
                Map my website
              </button>
            )}
            <button
              type="button"
              className="ghost"
              onClick={() => setSkipped(true)}
              disabled={status === 'loading'}
            >
              Skip for now
            </button>
          </div>
        </>
      )}
    </section>
  )
}
