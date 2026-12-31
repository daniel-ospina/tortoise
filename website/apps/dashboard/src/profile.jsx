// #1765: Profile tab + RecoveryBanner + shared add-method UI.
// Presentational — all state/handlers come from main.jsx (the router-less
// app shell). ExtractAddLoginMethodButtons mirrors the claim-card / Protect-
// screen markup (the third copy — now shared).
import React from 'react'
import { bannerCopy, unlinkAllowed } from './identity.js'
import { applyBackgroundInert, containTabFocus } from './dialogFocus.js'
import { ConnectedAgentsPanel } from './ConnectedAgentsPanel.jsx'

// ── RecoveryBanner ─────────────────────────────────────────────────────────
// Persistent security notice — .recovery-banner (protect-banner family),
// NOT the transient green .banner div. role="region" + keyboard CTA.
// Dismissal: no-dismiss when actionable (single confirmed method, linking
// on); TTL-dismiss when NOT actionable (unconfirmed email / linking off).
export function RecoveryBanner({ inv, onCta, dismissed, onDismiss, onResend, resendBusy }) {
  if (!inv) return null
  const actionable = !!inv.linking_available && !!inv.email_confirmed_at
  const showResend = !inv.email_confirmed_at
  return (
    <div className="recovery-banner" role="region" aria-label="Account recovery">
      <div className="recovery-banner-copy">{bannerCopy(inv)}</div>
      <div className="recovery-banner-actions">
        <button type="button" className="btn-submit" onClick={onCta}>
          Add a login method
        </button>
        {showResend && (
          <button type="button" className="ghost small" onClick={onResend} disabled={resendBusy}>
            {resendBusy ? 'Sending…' : 'Resend confirmation email'}
          </button>
        )}
        {!actionable && (
          <button type="button" className="ghost small" onClick={onDismiss} aria-label="Dismiss">
            ✕
          </button>
        )}
      </div>
    </div>
  )
}

// ── AddLoginMethodButtons ──────────────────────────────────────────────────
// The claim/protect "attach a login" family (3 buttons + collapsible
// email+password form + busy/error states). handlers as props:
//   onOAuth(provider), onEmail(email, password)
export function AddLoginMethodButtons({ busy, onOAuth, onEmail, error }) {
  const [showEmail, setShowEmail] = React.useState(false)
  const [email, setEmail] = React.useState('')
  const [password, setPassword] = React.useState('')
  return (
    <div className="claim-actions">
      <button onClick={() => onOAuth('github')} disabled={busy}>
        {busy ? 'Redirecting…' : 'Connect GitHub'}
      </button>
      <button onClick={() => onOAuth('google')} disabled={busy}>
        Connect Google login
      </button>
      <button onClick={() => setShowEmail(!showEmail)} disabled={busy}>
        Connect email and password
      </button>
      {showEmail && (
        <form
          className="inline-form claim-email-form"
          onSubmit={(e) => { e.preventDefault(); onEmail(email, password) }}
        >
          <input
            type="email" placeholder="you@example.com" aria-label="Email"
            value={email} onChange={(e) => setEmail(e.target.value)}
            autoComplete="email"
          />
          <input
            type="password" placeholder="Password (min 6 chars)" aria-label="Password"
            value={password} onChange={(e) => setPassword(e.target.value)}
            autoComplete="new-password" minLength={6}
          />
          <button type="submit" disabled={busy || !email.includes('@') || password.length < 6}>
            {busy ? 'Connecting…' : 'Connect email & password'}
          </button>
        </form>
      )}
      {error && <p className="error" role="alert">{error}</p>}
    </div>
  )
}

// ── ReauthDialog ───────────────────────────────────────────────────────────
// Re-auth gate UX (plan Task 4): password field → signInWithPassword;
// provider buttons → same-provider OAuth round. Covers the server's
// REAUTH_REQUIRED + the change-email + unlink gates.
export function ReauthDialog({
  open,
  busy,
  onClose,
  onPassword,
  onProvider,
  error,
  providers,
  passwordMode,
  reason,
  identityLoading = false,
  identityError = '',
  onRetryIdentity = null,
  dialogRef: externalDialogRef = null,
}) {
  const [password, setPassword] = React.useState('')
  // #2577 (a11y): APG modal containment — inert background + a Tab wrap at the
  // dialog boundary. Declared BEFORE the `!open` early return so the hook order
  // is stable across open/close.
  const internalDialogRef = React.useRef(null)
  const dialogRef = externalDialogRef || internalDialogRef
  React.useEffect(() => {
    if (!open || typeof document === 'undefined') return undefined
    const el = dialogRef.current
    if (!el) return undefined
    return applyBackgroundInert(el, document)
  }, [open])
  const availableKey = Array.isArray(providers) ? providers.join(',') : ''
  // Focus primary interactive control AFTER effect cleanups (e.g. ExportDialog
  // releasing background inertness on .dash-header) complete so real browsers
  // enforcing `inert` never drop initial autoFocus onto document.body.
  React.useEffect(() => {
    if (!open || typeof document === 'undefined') return undefined
    const el = dialogRef.current
    if (!el) return undefined
    if (!(el.contains && el.contains(document.activeElement))) {
      const target = el.querySelector(
        'input[type="password"]:not([disabled]), .claim-actions button:not([disabled]), button:not([disabled])',
      )
      if (target && typeof target.focus === 'function') target.focus()
      else if (typeof el.focus === 'function') el.focus()
    }
    return undefined
  }, [open, passwordMode, availableKey, identityLoading])
  if (!open) return null
  const available = providers && providers.length ? providers : []
  const hasPasswordMethod = available.includes('email')
  const showPasswordForm = hasPasswordMethod || passwordMode
  // #2392 (a11y): no password form → the first provider button is the
  // primary control; give it (and only it) initial focus.
  const focusProvider = !showPasswordForm
  return (
    <div className="modal-backdrop" onClick={() => { if (!busy) onClose() }}>
      <div className="modal" role="dialog" aria-modal="true" aria-label="Confirm it's you"
           ref={dialogRef}
           tabIndex={-1}
           onClick={(e) => e.stopPropagation()}
           onKeyDown={(e) => {
             // #2577: APG modal containment (see dialogFocus.js).
             if (e.key === 'Tab') { if (containTabFocus(e.currentTarget, { shiftKey: e.shiftKey })) e.preventDefault() }
             else if (e.key === 'Escape' && !busy) onClose()
           }}>
        <h2>Confirm it's you</h2>
        <p className="dim">{passwordMode
          ? 'You re-authenticated — now choose your new password.'
          : (reason || 'For security, sign in again before changing login methods.')}</p>
        {showPasswordForm && (
          <form className="inline-form claim-email-form" onSubmit={(e) => { e.preventDefault(); onPassword(password) }}>
            {/* #2392 (a11y): autoFocus the primary control on open — focus
                previously never moved into this dialog. Focus restore on
                close happens in main.jsx (closeReauth). */}
            <input
              type="password" placeholder={passwordMode ? 'New password' : 'Password'}
              aria-label={passwordMode ? 'New password' : 'Password'}
              autoFocus
              value={password} onChange={(e) => setPassword(e.target.value)}
              autoComplete={passwordMode ? 'new-password' : 'current-password'}
            />
            <button type="submit" disabled={busy || password.length < 6}>
              {busy ? 'Saving…' : (passwordMode ? 'Set new password' : 'Confirm')}
            </button>
          </form>
        )}
        <div className="claim-actions">
          {/* #1765 review P1: SAME-provider only — a different provider with a
              private email would auto-link a NEW user (account split). */}
          {available.includes('github') && (
            <button onClick={() => onProvider('github')} disabled={busy} autoFocus={focusProvider}>Sign in with GitHub</button>
          )}
          {available.includes('google') && (
            <button onClick={() => onProvider('google')} disabled={busy} autoFocus={focusProvider && !available.includes('github')}>Sign in with Google</button>
          )}
          {available.length === 0 && !showPasswordForm && (
            identityLoading ? (
              <p className="dim">Loading your sign-in methods…</p>
            ) : (
              <div>
                <p className="error" role="alert">
                  {identityError || 'Could not load your sign-in methods. Retry to continue.'}
                </p>
                {typeof onRetryIdentity === 'function' && (
                  <button
                    type="button"
                    className="small"
                    onClick={() => onRetryIdentity()}
                    disabled={busy}
                  >
                    Retry loading sign-in methods
                  </button>
                )}
              </div>
            )
          )}
        </div>
        {error && <p className="error" role="alert">{error}</p>}
        <button className="ghost small" onClick={() => { if (!busy) onClose() }} aria-label="Close" disabled={busy}>✕</button>
      </div>
    </div>
  )
}

// ── ProfileTab ─────────────────────────────────────────────────────────────
// Session-gated method list + API-key tier + add-method section. States per
// the membersStatus convention (status-classified, dim rows, retry).
export function ProfileTab({
  inv, loading, error, onRetry,
  onUnlink, unlinkBusy,
  onAddOAuth, onAddEmail, addBusy, addError,
  onResend, resendBusy,
  connectedAgentsProps = null,
}) {
  let identityBody = null
  if (loading) {
    identityBody = <p className="dim">Loading login methods…</p>
  } else if (error) {
    identityBody = (
      <div className="error-state">
        <p className="error">{error}</p>
        <button className="ghost small" onClick={onRetry}>Try again</button>
      </div>
    )
  } else if (inv) {
    const methods = inv.methods || []
    const removeDisabled = (n) => !unlinkAllowed(n) || unlinkBusy
    identityBody = (
      <>
        <h2>Login methods</h2>
        {methods.length === 0 && <p className="dim">No login methods yet.</p>}
        <div className="members-table-wrap" tabIndex={0} role="region" aria-label="Login methods table">
        <table className="members-table">
          <thead><tr><th>Method</th><th>Identifier</th><th>Status</th><th /></tr></thead>
          <tbody>
            {methods.map((m) => (
              <tr key={`${m.provider}:${m.provider_id}`}>
                <td>{m.provider === 'email' ? 'Email + password' : m.provider}</td>
                <td>{m.login ?? '—'}</td>
                <td>
                  {m.provider === 'email' ? 'Password sign-in' : (inv.email_confirmed_at ? 'Connected' : 'Email unconfirmed')}
                </td>
                <td>
                  {m.provider !== 'email' && (
                    <button
                      type="button" className="ghost small"
                      disabled={removeDisabled(inv.login_methods)}
                      onClick={() => {
                        const keep = inv.login_methods - 1
                        if (window.confirm(
                          `Remove ${m.provider} login from your account? You'll still have ${keep} way(s) to sign in.`
                        )) {
                          onUnlink(m.id ?? m.provider_id)  // unlink by the IDENTITY ROW id
                        }
                      }}
                    >
                      Remove
                    </button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        </div>

        <h3>Add a login method</h3>
        {inv.linking_available ? (
          <AddLoginMethodButtons busy={addBusy} onOAuth={onAddOAuth} onEmail={onAddEmail} error={addError} />
        ) : (
          <p className="dim">Adding login methods is not enabled yet — contact hello@premiselabs.co.</p>
        )}

        {!inv.email_confirmed_at && (
          <button className="ghost small" onClick={onResend} disabled={resendBusy}>
            {resendBusy ? 'Sending…' : 'Resend confirmation email'}
          </button>
        )}
      </>
    )
  }

  if (!identityBody && !connectedAgentsProps) {
    return null
  }

  // Keep ConnectedAgentsPanel mounted at a stable child position across
  // identity loading, error, and populated states so background identity
  // refreshes (e.g. window focus) never reset open agent permission edits.
  return (
    <section className="profile-tab">
      <div className="profile-identity-wrap">{identityBody}</div>
      {connectedAgentsProps && (
        <div
          key="connected-agents"
          className="profile-agents-wrap"
          style={{ marginTop: 28, paddingTop: 20, borderTop: '1px solid var(--border, rgba(255,255,255,0.12))' }}
        >
          <ConnectedAgentsPanel {...connectedAgentsProps} />
        </div>
      )}
    </section>
  )
}
