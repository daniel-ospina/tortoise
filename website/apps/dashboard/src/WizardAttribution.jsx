// #17566 D8: post-signup self-reported attribution screen.
//
// Owns the single-question prompt ("How did you first hear about us?"): the 13
// exact premise-labs#667 §3 radio options in order inside a fieldset/legend,
// the optional Other text input (max 200 chars, cleared when switching away),
// Continue (commits the selected answer) and Skip for now (available without a
// selection). Selecting a radio never auto-submits — Continue is the commit for
// every option, including Other and Prefer not to say.
import { useEffect, useId, useRef, useState } from 'react'
import { InlineSpinner } from './LoadingIndicator.jsx'
import {
  WIZARD_ATTRIBUTION_OPTIONS,
  WIZARD_ATTRIBUTION_QUESTION,
  WIZARD_ATTRIBUTION_HELPER,
  WIZARD_ATTRIBUTION_QUESTION_VERSION,
  WIZARD_ATTRIBUTION_FREE_TEXT_MAX,
  WIZARD_ATTRIBUTION_OTHER_LABEL,
  WIZARD_ATTRIBUTION_CONTINUE_LABEL,
  WIZARD_ATTRIBUTION_SKIP_LABEL,
} from './wizardFlow.js'

function attributionErrorMessage(status) {
  if (status === 401 || status === 403) return 'Your session ended — reload to sign in again.'
  if (status === 422) return 'That answer could not be saved. Check your selection and try again.'
  return 'Could not save your answer right now — try again.'
}

export function WizardAttribution({
  orgId = '',
  orgName = '',
  fetchImpl = null,
  apiBase = '/api',
  onDone = null,
} = {}) {
  const otherId = useId()
  const headingRef = useRef(null)
  const shownForOrgRef = useRef('')
  const mountedRef = useRef(true)
  const activeOrgRef = useRef(orgId)
  const submitSeqRef = useRef(0)
  if (activeOrgRef.current !== orgId) {
    activeOrgRef.current = orgId
    submitSeqRef.current += 1
  }
  const [selected, setSelected] = useState('')
  const [otherText, setOtherText] = useState('')
  const [busy, setBusy] = useState(false)
  const [pendingAction, setPendingAction] = useState('')
  const [error, setError] = useState('')

  // A submit belongs to the org it was issued for and to this mounted
  // instance: unmount or an org change invalidates any in-flight response.
  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      submitSeqRef.current += 1
    }
  }, [])

  // Switching organizations resets every control this screen owns (the parent
  // also keys the component by org, so this is belt-and-braces).
  useEffect(() => {
    setSelected('')
    setOtherText('')
    setBusy(false)
    setPendingAction('')
    setError('')
  }, [orgId])

  // Move focus to the question heading when the screen appears.
  useEffect(() => {
    if (headingRef.current && typeof headingRef.current.focus === 'function') {
      headingRef.current.focus()
    }
  }, [orgId])

  // Record the shown receipt only after this screen is visibly mounted, once
  // per org + session. The server dedupes atomically; a transport failure here
  // is silent (analytics must never break onboarding).
  useEffect(() => {
    if (!orgId || shownForOrgRef.current === orgId) return
    shownForOrgRef.current = orgId
    const doFetch = fetchImpl || (typeof fetch === 'function' ? fetch : null)
    if (!doFetch) return
    Promise.resolve(doFetch(
      `${apiBase}/v1/onboarding/attribution/shown?org_id=${encodeURIComponent(orgId)}`,
      {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
        body: JSON.stringify({
          org_id: orgId,
          question_version: WIZARD_ATTRIBUTION_QUESTION_VERSION,
        }),
      },
    )).catch(() => {})
  }, [orgId, fetchImpl, apiBase])

  function selectOption(id) {
    setSelected(id)
    setError('')
    if (id !== 'other') setOtherText('')
  }

  async function commit(skip) {
    if (busy || !mountedRef.current) return
    if (!skip && !selected) return
    const submittedOrgId = orgId
    const submittedToken = ++submitSeqRef.current
    const isCurrent = () => mountedRef.current
      && activeOrgRef.current === submittedOrgId
      && submitSeqRef.current === submittedToken
    setBusy(true)
    setPendingAction(skip ? 'skip' : 'submit')
    setError('')
    const doFetch = fetchImpl || (typeof fetch === 'function' ? fetch : null)
    if (!doFetch) {
      setError('Could not save your answer right now — try again.')
      setBusy(false)
      setPendingAction('')
      return
    }
    const payload = skip
      ? {
          org_id: orgId,
          question_version: WIZARD_ATTRIBUTION_QUESTION_VERSION,
          skipped: true,
        }
      : {
          org_id: orgId,
          question_version: WIZARD_ATTRIBUTION_QUESTION_VERSION,
          attribution_source: selected,
          ...(selected === 'other' && otherText.trim()
            ? { attribution_free_text: otherText.trim() }
            : {}),
        }
    try {
      const res = await doFetch(
        `${apiBase}/v1/onboarding/attribution?org_id=${encodeURIComponent(submittedOrgId)}`,
        {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
          body: JSON.stringify(payload),
        },
      )
      if (!isCurrent()) return
      if (!res || !res.ok) {
        setError(attributionErrorMessage(res && res.status))
        setBusy(false)
        setPendingAction('')
        return
      }
      let out = null
      try { out = await res.json() } catch { out = null }
      if (!isCurrent()) return
      const terminal = out && (out.status === 'answered' || out.status === 'skipped')
        ? out.status
        : (skip ? 'skipped' : 'answered')
      setBusy(false)
      setPendingAction('')
      if (typeof onDone === 'function') onDone(terminal, submittedOrgId)
    } catch {
      if (!isCurrent()) return
      setError('Could not save your answer right now — try again.')
      setBusy(false)
      setPendingAction('')
    }
  }

  return (
    <div className="attribution-step">
      {orgName && <p className="welcome-eyebrow">{orgName}</p>}
      <h1 className="welcome-title" ref={headingRef} tabIndex={-1}>
        {WIZARD_ATTRIBUTION_QUESTION}
      </h1>
      <p className="welcome-lede">{WIZARD_ATTRIBUTION_HELPER}</p>
      <form aria-busy={busy} onSubmit={(event) => { event.preventDefault(); commit(false) }}>
        <fieldset className="attribution-fieldset">
          <legend className="sr-only">{WIZARD_ATTRIBUTION_QUESTION}</legend>
          <div className="attribution-options">
            {WIZARD_ATTRIBUTION_OPTIONS.map((opt) => (
              <label
                key={opt.id}
                className={'attribution-option' + (selected === opt.id ? ' selected' : '')}
              >
                <input
                  type="radio"
                  name="attribution_source"
                  value={opt.id}
                  checked={selected === opt.id}
                  onChange={() => selectOption(opt.id)}
                  disabled={busy}
                />
                <span>{opt.label}</span>
              </label>
            ))}
          </div>
        </fieldset>
        {selected === 'other' && (
          <label className="attribution-other" htmlFor={otherId}>
            <span className="small">{WIZARD_ATTRIBUTION_OTHER_LABEL}</span>
            <input
              id={otherId}
              type="text"
              inputMode="text"
              autoComplete="off"
              maxLength={WIZARD_ATTRIBUTION_FREE_TEXT_MAX}
              value={otherText}
              disabled={busy}
              onChange={(event) => setOtherText(event.target.value.slice(0, WIZARD_ATTRIBUTION_FREE_TEXT_MAX))}
            />
          </label>
        )}
        {error && <p className="error" role="alert">{error}</p>}
        <div className="wizard-nav-actions attribution-actions">
          <button
            type="submit"
            className="btn-primary"
            disabled={!selected || busy}
            aria-busy={busy && pendingAction === 'submit'}
          >
            {busy && pendingAction === 'submit' && <InlineSpinner />}
            {busy && pendingAction === 'submit' ? 'Saving…' : WIZARD_ATTRIBUTION_CONTINUE_LABEL}
          </button>
          <button
            type="button"
            className="ghost"
            disabled={busy}
            aria-busy={busy && pendingAction === 'skip'}
            onClick={() => commit(true)}
          >
            {busy && pendingAction === 'skip' && <InlineSpinner />}
            {WIZARD_ATTRIBUTION_SKIP_LABEL}
          </button>
        </div>
      </form>
    </div>
  )
}
