import React, { useEffect, useEffectEvent, useRef, useState } from 'react'
import { graphLabel, selectorGraphs } from './packs.js'
import { revealablePlaintext } from './sessionKey.js'

const ROOT = '/v1/permissions/'
const RESTRICTED = 'restricted_exec_hr_finance'
const presets = { org_open: 'Org Open', team_scoped: 'Team Scoped', [RESTRICTED]: 'Restricted' }
const kinds = { owner: 'Owner', steward: 'Steward', preset: 'Preset', jit: 'Temporary (JIT)' }
const isPublicPublishable = s => s?.is_public_queryable === true && s?.preset !== RESTRICTED

function isWrongOrg(orgId, data, rows) {
  if (!orgId) return false
  if (data?.org_id && data.org_id !== orgId) return true
  if (Array.isArray(rows) && rows.some(r => r?.org_id && r.org_id !== orgId)) return true
  return false
}

const pendingByOrg = new Map()
const versionByOrg = new Map()
const removalsByOrg = new Map()
const orgSyncListeners = new Set()
function notifyOrgSync() {
  for (const listener of orgSyncListeners) listener()
}
function orgRemovals(orgId) {
  const key = orgId || ''
  let entry = removalsByOrg.get(key)
  if (!entry) {
    entry = { spaces: new Map(), endpoints: new Map(), grants: new Map() }
    removalsByOrg.set(key, entry)
  }
  return entry
}
function recordOrgRemoval(orgId, kind, id) {
  if (!id) return
  const key = orgId || ''
  const nextVersion = (versionByOrg.get(key) || 0) + 1
  orgRemovals(orgId)[kind].set(id, nextVersion)
  notifyOrgSync()
}
function activeRemovalSet(orgId, kind, dataVersion) {
  const entry = removalsByOrg.get(orgId || '')
  const ids = new Set()
  if (!entry) return ids
  for (const [id, atVersion] of entry[kind]) {
    if (atVersion > dataVersion) ids.add(id)
  }
  return ids
}
function pruneOrgRemovals(orgId, dataVersion) {
  const entry = removalsByOrg.get(orgId || '')
  if (!entry) return
  for (const map of [entry.spaces, entry.endpoints, entry.grants]) {
    for (const [id, atVersion] of map) {
      if (atVersion <= dataVersion) map.delete(id)
    }
  }
}
function orgRemovalStamp(orgId) {
  const entry = removalsByOrg.get(orgId || '')
  if (!entry) return ''
  return [entry.spaces, entry.endpoints, entry.grants]
    .map(m => [...m.entries()].map(([id, v]) => `${id}@${v}`).join(','))
    .join('|')
}
function orgMutationState(orgId) {
  const key = orgId || ''
  return {
    pending: (pendingByOrg.get(key) || 0) > 0,
    version: versionByOrg.get(key) || 0,
    removalStamp: orgRemovalStamp(orgId),
  }
}
function acquireOrgMutation(orgId) {
  const key = orgId || ''
  if ((pendingByOrg.get(key) || 0) > 0) return false
  pendingByOrg.set(key, 1)
  notifyOrgSync()
  return true
}
function releaseOrgMutation(orgId, bumpVersion = false) {
  const key = orgId || ''
  pendingByOrg.delete(key)
  if (bumpVersion) versionByOrg.set(key, (versionByOrg.get(key) || 0) + 1)
  notifyOrgSync()
}
function useOrgMutationState(orgId) {
  const [state, setState] = useState(() => orgMutationState(orgId))
  useEffect(() => {
    const sync = () => setState(prev => {
      const next = orgMutationState(orgId)
      return prev.pending === next.pending && prev.version === next.version && prev.removalStamp === next.removalStamp
        ? prev
        : next
    })
    sync()
    orgSyncListeners.add(sync)
    return () => orgSyncListeners.delete(sync)
  }, [orgId])
  return state
}

function params(values) {
  const query = new URLSearchParams()
  for (const [name, value] of Object.entries(values)) {
    if (value) query.set(name, value)
  }
  return query.size ? `?${query}` : ''
}

// The dashboard's api function is recreated on render. Only a change of
// resource or an explicit refresh should repeat a read.
function useRead(permRequest, path, version = 0) {
  const [result, setResult] = useState({})
  const [attempt, setAttempt] = useState(0)
  const read = useEffectEvent((signal) => permRequest(ROOT + path, { signal }))
  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    read(signal).then(data => {
      if (!signal.aborted) setResult({ path, version, attempt, data, dataVersion: version })
    }).catch(error => {
      if (!signal.aborted) setResult(prev => ({
        path, version, attempt, error,
        data: prev.path === path ? prev.data : undefined,
        dataVersion: prev.path === path ? prev.dataVersion : -1,
      }))
    })
    return () => controller.abort()
  }, [path, version, attempt])
  const loading = result.path !== path || result.version !== version || result.attempt !== attempt
  return {
    loading, data: result.path === path ? result.data : undefined,
    dataVersion: result.path === path && typeof result.dataVersion === 'number' ? result.dataVersion : -1,
    error: loading ? null : result.error, retry: () => setAttempt(n => n + 1),
  }
}

function ReadStatus({ loading, error, retry }) {
  if (loading) return <p role="status" className="dim">Loading…</p>
  if (error) return <p role="alert" className="error">
    Couldn’t load the latest data. {error.message}{' '}
    <button type="button" className="ghost small" onClick={retry}>Retry</button>
  </p>
}

function SpacePicker({ spaces, label, empty = 'Choose a space', ...props }) {
  return <label>{label}
    <select {...props}>
      <option value="">{empty}</option>
      {spaces.map(s => <option value={s.scope_id} key={s.scope_id}>{s.name}</option>)}
    </select>
  </label>
}

function Rollout({ config, spaces = config.spaces ?? [], graphId, graphCount, otherGraphsHaveUntagged, mutate }) {
  const [mode, setMode] = useState(config.enabled ? config.mode : 'off')
  const [space, setSpace] = useState(config.default_space_id || '')
  const [confirmed, setConfirmed] = useState(false)
  const enabled = mode !== 'off'
  const validSpace = spaces.some(s => s.scope_id === space) ? space : ''
  if (space !== validSpace) setSpace(validSpace)
  const count = config.unscoped_item_count
  const warn = mode === 'enforce' && (count > 0 || graphCount > 1 || otherGraphsHaveUntagged)
  const needsConfirmation = warn && !(config.enabled && config.mode === 'enforce')
  function changeMode(nextMode) {
    setMode(nextMode)
    setConfirmed(false)
  }
  return <form className="card" onSubmit={e => {
    e.preventDefault()
    if (needsConfirmation && !confirmed) return
    mutate('config', { enabled, mode, default_space_id: validSpace || null, graph_id: graphId }, 'Settings saved.', 'PUT')
  }}>
    <div className="perm-line">
      <h4>Access rules</h4>
      <label className="perm-check">
        <input type="checkbox" role="switch" aria-label="Enable permissions" checked={enabled}
          onChange={e => changeMode(e.target.checked ? 'shadow' : 'off')} />
        {enabled ? 'On' : 'Off'}
      </label>
      <label>Rollout mode
        <select value={mode} onChange={e => changeMode(e.target.value)}>
          <option value="off">Off</option>
          <option value="shadow">Shadow — audit only</option>
          <option value="enforce">Enforce — active</option>
        </select>
      </label>
      <SpacePicker label="Default space" spaces={spaces} empty="No default"
        value={validSpace} onChange={e => setSpace(e.target.value)} />
      <button disabled={needsConfirmation && !confirmed}>Save settings</button>
    </div>
    {warn && <div className="perm-warning">
      <p role="alert">
        Enforcement applies organization-wide across all graphs. Unscoped items are hidden in Enforce mode.
        {count > 0 && ` The selected graph has ${count} untagged items.`}
        {otherGraphsHaveUntagged ? ' Other graphs also have untagged items.'
          : graphCount > 1 && ' Review untagged items in the other graphs before enforcing.'}
      </p>
      {needsConfirmation && <label className="perm-check">
        <input type="checkbox" checked={confirmed} onChange={e => setConfirmed(e.target.checked)} />
        Confirm organization-wide enforcement
      </label>}
    </div>}
    {mode === 'shadow' && <p className="dim">See which requests would be blocked in the audit log before you enforce the rules.</p>}
  </form>
}

function Remove({ path, name, mutate, action = 'Revoke', detail, onRemoved }) {
  const [confirm, setConfirm] = useState(false)
  return confirm ? <div className="perm-line">
    <span>{action} {name}?{detail ? ` ${detail}` : ''}</span>
    <button type="button" className="ghost small" onClick={() => setConfirm(false)}>Cancel</button>
    <button type="button" className="small" onClick={async () => {
      if (await mutate(path, undefined, `${name} removed.`, 'DELETE', onRemoved)) {
        setConfirm(false)
      }
    }}>Confirm {action.toLowerCase()}</button>
  </div> : <button type="button" className="ghost small" aria-label={`${action} ${name}`}
    onClick={() => setConfirm(true)}>{action}</button>
}

function Spaces({ spaces, graphName, mutate, setIssued, onSpaceDeleted }) {
  const [preset, setPreset] = useState('team_scoped')
  const [duplicateError, setDuplicateError] = useState('')
  const existingIds = new Set(spaces.map(s => String(s.scope_id || '').trim().toLowerCase()))
  async function create(e) {
    e.preventDefault()
    const form = e.currentTarget
    const data = new FormData(form)
    const rawId = data.get('id').trim()
    const normalizedId = rawId.toLowerCase()
    if (existingIds.has(normalizedId)) {
      setDuplicateError(`Space ID "${normalizedId}" already exists. Choose a different ID to avoid overwriting its rules.`)
      return
    }
    setDuplicateError('')
    if (await mutate('spaces', {
      scope_id: normalizedId, name: data.get('name').trim(), preset,
      description: data.get('description').trim(),
      is_public_queryable: preset !== RESTRICTED && data.has('public'),
    }, 'Space created.')) {
      form.reset()
      setPreset('team_scoped')
    }
  }

  return <div className="card">
    <h4>Spaces</h4>
    {spaces.length === 0 && <p className="dim">Create a space to group items with the same access rules.</p>}
    {spaces.map(s => <div key={s.scope_id} className="perm-row">
      <div>
        <strong>{s.name}</strong> <code>{s.scope_id}</code>
        <span className="badge">{presets[s.preset] || s.preset}</span>
        {isPublicPublishable(s) && <span className="badge perm-safe">Public API Safe</span>}
        <p className="dim">{s.description}</p>
      </div>
      <span>{s.item_count} {s.item_count === 1 ? 'item' : 'items'} in {graphName}</span>
      <Remove action="Delete" path={`spaces/${encodeURIComponent(s.scope_id)}`} name={s.name} mutate={mutate}
        detail="Removes this space and its assignments across all graphs, and revokes public endpoints left without spaces."
        onRemoved={() => {
          onSpaceDeleted?.(s.scope_id)
          setIssued(existing => {
            if (!existing || !Array.isArray(existing.allowed_scope_ids) || !existing.allowed_scope_ids.includes(s.scope_id)) return existing
            const remaining = existing.allowed_scope_ids.filter(id => id !== s.scope_id)
            return remaining.length ? { ...existing, allowed_scope_ids: remaining } : null
          })
        }} />
    </div>)}
    {duplicateError && <p role="alert" className="error">{duplicateError}</p>}
    <form className="perm-line" onSubmit={create}>
      <label>Space name<input required name="name" /></label>
      <label>Space ID<input required name="id" placeholder="product_docs" pattern="[a-zA-Z0-9_\-]+" onChange={() => setDuplicateError('')} /></label>
      <label>Preset<select value={preset} onChange={e => setPreset(e.target.value)}>
        {Object.entries(presets).map(([id, name]) => <option value={id} key={id}>{name}</option>)}
      </select></label>
      <label>Description<input name="description" /></label>
      <label className="perm-check"><input key={preset} name="public" type="checkbox" disabled={preset === RESTRICTED} />
        Public API Safe</label>
      <button>Create space</button>
    </form>
  </div>
}

function ItemList({ api, orgId, spaces, graphId, version }) {
  const [filter, setFilter] = useState('')
  const validFilter = spaces.some(s => s.scope_id === filter) ? filter : ''
  if (filter !== validFilter) setFilter(validFilter)
  const request = useRead(api, 'items/scopes' + params({ org_id: orgId, graph_id: graphId, scope_id: validFilter, limit: 100 }), version)
  const items = request.data?.items ?? request.data
  const wrongOrg = isWrongOrg(orgId, request.data, items)
  return <>
    <SpacePicker label="Filter items" spaces={spaces} empty="All spaces" value={validFilter}
      onChange={e => setFilter(e.target.value)} />
    <ReadStatus {...request} />
    {!request.loading && !request.error && (wrongOrg
      ? <p role="alert" className="error">Items loaded for another organization. Check the selected organization and reload.</p>
      : Array.isArray(items)
        ? (items.length ? items.map(item => <p key={item.item_id}><code>{item.item_id}</code> {item.scope_id || 'Untagged'}</p>)
          : <p>No items found.</p>) : <p role="alert">Couldn’t read the item list.</p>)}
  </>
}

function Assignment({ api, orgId, spaces, graphId, version, mutate, graphName }) {
  const [space, setSpace] = useState('')
  const [open, setOpen] = useState(false)
  const target = spaces.find(s => s.scope_id === space)
  if (space && !target) setSpace('')
  const body = { graph_id: graphId, scope_id: space }
  return <div className="card">
    <h4>Assign items · {graphName}</h4>
    <p className="dim">Backfill assigns only untagged items. Existing assignments stay in place.</p>
    <div className="perm-line">
      <SpacePicker label="Destination space" spaces={spaces} value={target ? space : ''}
        onChange={e => setSpace(e.target.value)} />
      <button type="button" disabled={!target} onClick={() => mutate('backfill', { ...body, overwrite: false },
        result => `Assigned ${result.assigned_count} items. Skipped ${result.skipped_existing} already assigned.`
      )}>Backfill untagged items</button>
    </div>
    {isPublicPublishable(target) && <p className="perm-warning">Public endpoints can read items assigned to this space. Check that they contain no sensitive information.</p>}
    <details onToggle={e => setOpen(e.currentTarget.open)}>
      <summary>View and assign individual items</summary>
      {open && <>
        <form className="perm-line" onSubmit={async e => {
          e.preventDefault()
          const form = e.currentTarget
          const ids = new FormData(form).get('ids').split(/[,\s]+/).filter(Boolean)
          if (ids.length && await mutate('items/scopes', { ...body, item_ids: ids }, 'Items assigned.')) form.reset()
        }}>
          <label>Item IDs, separated by commas<input name="ids" required /></label>
          <button disabled={!target}>Assign to destination</button>
        </form>
        <ItemList api={api} orgId={orgId} spaces={spaces} graphId={graphId} version={version} />
      </>}
    </details>
  </div>
}

function Grants({ spaces, grants, members, mutate, onGrantRevoked }) {
  const [kind, setKind] = useState('preset')
  const people = members.filter(m => m.user_id && m.status !== 'invited')
  const active = grants.filter(g => g.status === 'active')
  async function add(e) {
    e.preventDefault()
    const form = e.currentTarget
    const data = new FormData(form)
    const hours = data.get('hours')
    if (await mutate('grants', {
      principal_id: data.get('person').trim(), scope_id: data.get('space'),
      grant_kind: kind, ttl_seconds: hours ? Number(hours) * 3600 : null,
    }, 'Access granted.')) {
      form.reset()
      setKind('preset')
    }
  }

  return <div className="card">
    <h4>Access grants</h4>
    {!active.length && <p className="dim">No active grants.</p>}
    {active.map(g => <div className="perm-row" key={g.grant_id}>
      <div><code>{g.principal_id}</code> · {g.scope_id} <span className="badge">{kinds[g.grant_kind] || g.grant_kind}</span>
        <p className="dim">{g.expires_at ? `Expires ${new Date(g.expires_at).toLocaleString()}` : 'No expiry'}</p>
      </div>
      <Remove path={`grants/${encodeURIComponent(g.grant_id)}`} name={`access for ${g.principal_id} to ${g.scope_id}`} mutate={mutate}
        onRemoved={() => onGrantRevoked?.(g.grant_id)} />
    </div>)}
    <form className="perm-line" onSubmit={add}>
      {people.length ? <label>Member<select name="person" required defaultValue="">
        <option value="">Choose a member</option>
        {people.map(m => <option key={m.user_id} value={m.user_id}>{m.email || m.user_id}</option>)}
      </select></label> : <label>Member ID<input required name="person" placeholder="User UUID" /></label>}
      <SpacePicker label="Grant space" spaces={spaces} name="space" required />
      <label>Access type<select value={kind} onChange={e => setKind(e.target.value)}>
        {Object.entries(kinds).map(([id, name]) => <option key={id} value={id}>{name}</option>)}
      </select></label>
      {kind === 'jit' && <label>Expiry in hours (optional)<input name="hours" type="number" min="1" /></label>}
      <button>Grant access</button>
    </form>
  </div>
}

function Copy({ label, text, onFail }) {
  const [message, setMessage] = useState('')
  return <div className="perm-line">
    <button className="ghost small" type="button" onClick={async () => {
      try {
        await navigator.clipboard.writeText(text)
        setMessage('Copied')
      } catch {
        setMessage(onFail
          ? 'Copy failed. The key is revealed and selected — copy it manually.'
          : 'Copy failed. Select the text and copy it manually.')
        onFail?.()
      }
    }}>{label}</button>
    <span role="status">{message}</span>
  </div>
}

function KeyReveal({ issued, dismiss }) {
  const [revealed, setRevealed] = useState(false)
  const [copyFailed, setCopyFailed] = useState(false)
  const cardRef = useRef(null)
  const keyRef = useRef(null)
  // One-time secrets are rendered above the create form, so move focus to the
  // reveal when it mounts (also scrolls it into view and announces it).
  useEffect(() => { cardRef.current?.focus() }, [])
  // A masked key cannot be copied manually; reveal and select it on failure.
  useEffect(() => {
    if (!revealed || !copyFailed) return
    const el = keyRef.current
    if (!el) return
    const range = document.createRange()
    range.selectNodeContents(el)
    const selection = window.getSelection()
    if (selection) {
      selection.removeAllRanges()
      selection.addRange(range)
    }
    setCopyFailed(false)
  }, [revealed, copyFailed])
  // Keep credentials out of command history and only use the documented
  // public host in a command a user may paste into their shell.
  const url = `https://api.premiselabs.co/v1/public/${encodeURIComponent(issued.slug)}/query`
  const curl = [
    `curl -X POST '${url}'`,
    "  -H 'Content-Type: application/json'",
    `  -d '{"query":"What is new?","limit":5}'`,
  ].join(' \\' + '\n')
  return <div className="perm-key" tabIndex={-1} ref={cardRef}>
    <strong>Save your optional read-only API key now. It’s shown only once.</strong>
    <div className="perm-line">
      <code ref={keyRef}>{revealed ? issued.api_key : '••••••••••••••••••••••••'}</code>
      <button type="button" className="ghost small" onClick={() => setRevealed(r => !r)}>
        {revealed ? 'Hide key' : 'Reveal key'}
      </button>
      <Copy text={issued.api_key} label="Copy key" onFail={() => {
        setRevealed(true)
        setCopyFailed(true)
      }} />
    </div>
    <p>Anyone with this public URL can run read-only queries while Enforce mode is active. Use the optional key above with standard <code>/v1/search</code> or MCP clients.</p>
    <pre>{curl}</pre>
    <div className="perm-line">
      <Copy text={curl} label="Copy curl" />
      <button type="button" className="small" onClick={dismiss}>I’ve saved the key</button>
    </div>
  </div>
}

function TestQuery({ permRequest, orgId, slug }) {
  const [query, setQuery] = useState('')
  const [pending, setPending] = useState(false)
  const [result, setResult] = useState(null)
  const [error, setError] = useState('')
  const activeRef = React.useRef(true)
  useEffect(() => {
    activeRef.current = true
    return () => { activeRef.current = false }
  }, [])
  async function run(e) {
    e.preventDefault()
    if (pending || !query.trim()) return
    setPending(true)
    setResult(null)
    setError('')
    try {
      const data = await permRequest(`${ROOT}public-endpoints/${encodeURIComponent(slug)}/test`, {
        method: 'POST', body: JSON.stringify({ ...(orgId ? { org_id: orgId } : {}), query: query.trim(), limit: 5 }),
      })
      if (activeRef.current) setResult(data)
    } catch (err) {
      if (activeRef.current) setError(err.message)
    } finally {
      if (activeRef.current) setPending(false)
    }
  }

  return <>
    <form className="perm-line" onSubmit={run}>
      <label>Test Public Query<input value={query} disabled={pending} required onChange={e => {
        setQuery(e.target.value)
        setResult(null)
        setError('')
      }} /></label>
      <button disabled={!query.trim() || pending}>{pending ? 'Running…' : 'Run'}</button>
    </form>
    {error && <p role="alert" className="error">{error}</p>}
    {result && <div role="status">
      {result.count} {result.count === 1 ? 'result' : 'results'}
      {result.scope_enforced === true
        ? <span className="badge perm-safe">Scope enforced</span>
        : <span className="badge perm-warning">Scope enforcement unconfirmed</span>}
      <pre>{JSON.stringify(result.results, null, 2)}</pre>
    </div>}
  </>
}

function PublicApi({ permRequest, orgId, endpoints, spaces, graphId, graphName, mutate, issued, setIssued, onEndpointRevoked, version }) {
  const safe = spaces.filter(isPublicPublishable)
  const active = endpoints.filter(ep => !ep.revoked_at)
  const [selected, setSelected] = useState([])
  const allowed = safe.map(s => s.scope_id).filter(id => selected.includes(id))
  if (selected.length !== allowed.length) setSelected(allowed)
  async function create(e) {
    e.preventDefault()
    const form = e.currentTarget
    const data = new FormData(form)
    const slug = data.get('slug').trim().toLowerCase()
    if (!allowed.length || issued) return
    if (await mutate('public-endpoints', {
      public_slug: slug, label: data.get('label').trim(), graph_id: graphId, allowed_scope_ids: allowed,
    }, result => {
      const key = revealablePlaintext(result?.api_key)
      if (!key) return 'No key was returned. Check the endpoint list before trying again.'
      setIssued({ api_key: key, slug: result?.public_slug || slug, key_id: result?.key_id || null, allowed_scope_ids: allowed })
      return 'Endpoint created. Save your one-time API key above now.'
    })) {
      form.reset()
      setSelected([])
    }
  }

  return <div className="card">
    <h4>Public product API</h4>
    <p className="dim">Anyone who knows the public URL can query published content without an API key while Enforce mode is active. Publish only non-sensitive product information.</p>
    {!active.length && <p>No active endpoints.</p>}
    {active.map(ep => <div key={ep.key_id} className="perm-endpoint" role="group" aria-label={ep.public_slug}>
      <div className="perm-row">
        <div>
          <strong>{ep.label}</strong> <code>{ep.public_slug}</code>
          <p className="dim">{ep.graph_id || 'Default graph'} · {(ep.allowed_scope_ids || []).join(', ')}</p>
          <code>{ep.query_url}</code>
        </div>
        <Remove name={ep.public_slug} path={`public-endpoints/${encodeURIComponent(ep.key_id)}`} mutate={mutate}
          onRemoved={() => {
            onEndpointRevoked?.(ep.key_id)
            if (issued && ((issued.key_id && issued.key_id === ep.key_id) || issued.slug === ep.public_slug)) {
              setIssued(null)
            }
          }} />
      </div>
      <TestQuery key={`${ep.public_slug}:${(ep.allowed_scope_ids || []).join(',')}:${version}`} permRequest={permRequest} orgId={orgId} slug={ep.public_slug} />
    </div>)}
    {!safe.length ? <p className="dim">Create a Public API Safe space to publish an endpoint.</p> :
      <form onSubmit={create}>
        <fieldset>
          <legend>Spaces to publish · {graphName}</legend>
          <div className="perm-line">
            {safe.map(s => <label key={s.scope_id} className="perm-check">
              <input type="checkbox" checked={allowed.includes(s.scope_id)} onChange={e =>
                setSelected(e.target.checked ? [...allowed, s.scope_id] : allowed.filter(id => id !== s.scope_id))} />
              {s.name}
            </label>)}
          </div>
        </fieldset>
        <div className="perm-line">
          <label>Public slug<input required name="slug" pattern="[a-zA-Z0-9_\-]+" placeholder="product" /></label>
          <label>Endpoint label<input required name="label" /></label>
          <button disabled={!allowed.length || !!issued}>Create public endpoint</button>
        </div>
      </form>}
  </div>
}

const auditTypes = {
  policy_shadow_would_deny: 'Would be blocked in Enforce mode',
  policy_denied: 'Blocked by policy',
}

function Activity({ api, orgId, version, mutate, audit }) {
  const [filter, setFilter] = useState('')
  const request = useRead(api, audit
    ? 'audit' + params({ org_id: orgId, limit: 50, event_type: filter })
    : 'quarantine' + params({ org_id: orgId, status: 'pending' }), version)
  const rows = audit ? request.data?.events : request.data?.items
  const wrongOrg = isWrongOrg(orgId, request.data, rows)
  return <>
    {audit && <label>Audit events<select value={filter} onChange={e => setFilter(e.target.value)}>
      <option value="">All events</option>
      {Object.entries(auditTypes).map(([id, name]) => <option key={id} value={id}>{name}</option>)}
    </select></label>}
    <ReadStatus {...request} />
    {!request.loading && !request.error && (wrongOrg
      ? <p role="alert" className="error">Activity loaded for another organization. Check the selected organization and reload.</p>
      : Array.isArray(rows) ? <>
        {!rows.length && <p>{audit ? 'No matching events.' : 'No pending writes.'}</p>}
        {rows.map((row, i) => {
          const id = row.quarantine_id ?? row.id
          const title = audit ? auditTypes[row.event_type] || row.event_type : row.item_id || id
          return <div key={audit ? row.event_id ?? i : id ?? i} className="perm-row">
            <div>
              <strong>{title}</strong> {row.created_at && new Date(row.created_at).toLocaleString()}
              <p className="dim">{[row.principal_id, row.scope_id, row.reason].filter(x => typeof x === 'string').join(' · ')}</p>
              <details><summary>Details</summary><pre>{JSON.stringify(row, null, 2)}</pre></details>
            </div>
            {!audit && ['approve', 'reject'].map(decision => <button type="button" key={decision}
              className={decision === 'approve' ? 'small' : 'ghost small'} disabled={id == null}
              onClick={() => mutate(`quarantine/${encodeURIComponent(id)}/decision`, { decision },
                decision === 'approve' ? 'Write approved.' : 'Write rejected.')}>
              {decision === 'approve' ? 'Approve' : 'Reject'}
            </button>)}
          </div>
        })}
      </> : <p role="alert">Couldn’t read the activity list.</p>)}
  </>
}

function Disclosure({ title, children }) {
  const [open, setOpen] = useState(false)
  return <details className="card" onToggle={e => setOpen(e.currentTarget.open)}>
    <summary>{title}</summary>
    {open && children}
  </details>
}

function GraphPermissions({
  api: permRequest, orgId, graphId, graphName, graphPicker, graphCount, otherGraphsHaveUntagged,
  recordUntagged, members, onBilling, issued, setIssued, graphsStatus, onRetryGraphs,
}) {
  const { pending, version } = useOrgMutationState(orgId)
  const [error, setError] = useState('')
  const [message, setMessage] = useState('')
  const request = useRead(permRequest, 'config' + params({ org_id: orgId, graph_id: graphId }), version)
  const { data: config, dataVersion, error: failure, loading } = request
  const wrongOrg = isWrongOrg(orgId, config)
  useEffect(() => {
    if (!loading && !failure && !wrongOrg && config && dataVersion >= 0) {
      pruneOrgRemovals(orgId, dataVersion)
    }
  }, [orgId, loading, failure, wrongOrg, config, dataVersion])
  const reportUntagged = useEffectEvent(count => recordUntagged(graphId, count))
  const clearIssued = useEffectEvent(() => setIssued(null))
  const markIssuedSeenActive = useEffectEvent(() => {
    setIssued(existing => (existing && !existing.seen_active ? { ...existing, seen_active: true } : existing))
  })
  const count = config?.unscoped_item_count
  const hasCurrentCount = !loading && !failure && !wrongOrg && config?.entitled && !config?.schema_pending
  const endpoints = config?.public_endpoints || []
  const matchingEndpoint = issued?.key_id ? endpoints.find(ep => ep.key_id === issued.key_id) : null
  const issuedActiveNow = Boolean(hasCurrentCount && matchingEndpoint && !matchingEndpoint.revoked_at)
  const issuedRevoked = Boolean(
    issued && hasCurrentCount && (
      Boolean(matchingEndpoint?.revoked_at) ||
      (issued.seen_active && !matchingEndpoint) ||
      (Array.isArray(issued.allowed_scope_ids) && issued.allowed_scope_ids.length > 0 &&
        !issued.allowed_scope_ids.some(id => (config.spaces || []).some(s => s.scope_id === id)))
    ),
  )
  useEffect(() => {
    if (hasCurrentCount && typeof count === 'number') reportUntagged(count)
  }, [hasCurrentCount, count])
  useEffect(() => {
    if (issuedActiveNow) markIssuedSeenActive()
  }, [issuedActiveNow])
  useEffect(() => {
    if (issuedRevoked) clearIssued()
  }, [issuedRevoked])

  // The proxy reports upstream 501 as a retryable 503 with upstreamStatus.
  if (!config && loading) return null
  if ([404, 501].includes(failure?.status) || failure?.upstreamStatus === 501) {
    return null
  }
  const busy = loading || pending

  async function mutate(path, body, success, method = 'POST', onCommitted) {
    if (busy || failure || wrongOrg || !config?.entitled || config?.schema_pending || !graphId) return false
    if (!acquireOrgMutation(orgId)) return false
    setError('')
    setMessage('')
    let succeeded = false
    try {
      const targetPath = method === 'DELETE'
        ? path + (path.includes('?') ? '&' : '?') + (orgId ? new URLSearchParams({ org_id: orgId }).toString() : '')
        : path
      const cleanPath = targetPath.endsWith('?') || targetPath.endsWith('&') ? targetPath.slice(0, -1) : targetPath
      const payload = body === undefined
        ? undefined
        : (orgId ? { org_id: orgId, ...body } : body)
      const result = await permRequest(ROOT + cleanPath, {
        method,
        ...(payload !== undefined ? { body: JSON.stringify(payload) } : {}),
      })
      onCommitted?.(result)
      setMessage(typeof success === 'function' ? success(result) : success)
      succeeded = true
      return true
    } catch (err) {
      setError(err.message)
      return false
    } finally {
      releaseOrgMutation(orgId, succeeded)
    }
  }

  const removedSpaceIds = activeRemovalSet(orgId, 'spaces', dataVersion)
  const revokedEndpointKeyIds = activeRemovalSet(orgId, 'endpoints', dataVersion)
  const revokedGrantIds = activeRemovalSet(orgId, 'grants', dataVersion)
  const spaces = (config?.spaces ?? []).filter(s => !removedSpaceIds.has(s.scope_id))
  const markSpaceDeleted = scopeId => recordOrgRemoval(orgId, 'spaces', scopeId)
  const markEndpointRevoked = keyId => recordOrgRemoval(orgId, 'endpoints', keyId)
  const markGrantRevoked = grantId => recordOrgRemoval(orgId, 'grants', grantId)
  const visibleGrants = (config?.grants ?? []).filter(g => !revokedGrantIds.has(g.grant_id) && !removedSpaceIds.has(g.scope_id))
  const visibleEndpoints = (config?.public_endpoints ?? [])
    .filter(ep => !revokedEndpointKeyIds.has(ep.key_id))
    .reduce((acc, ep) => {
      if (!removedSpaceIds.size) { acc.push(ep); return acc }
      const original = ep.allowed_scope_ids || []
      const remaining = original.filter(id => !removedSpaceIds.has(id))
      if (original.length > 0 && remaining.length === 0 && !ep.revoked_at) return acc
      acc.push(remaining.length === original.length ? ep : { ...ep, allowed_scope_ids: remaining })
      return acc
    }, [])
  return <section className="settings-home permissions" aria-labelledby="permissions-heading">
    <h3 id="permissions-heading">Permissions</h3>
    <ReadStatus {...request} />
    {wrongOrg ? <p role="alert" className="error">Permissions loaded for another organization. Check the selected organization and reload.</p>
      : config?.entitled === false ? <div className="card">
        <h4>Upgrade to Team or Enterprise</h4>
        <p>Control who can access each space and publish a read-only API for public product information.</p>
        <a href="#/billing" onClick={e => {
          if (onBilling && !e.metaKey && !e.ctrlKey) { e.preventDefault(); onBilling() }
        }}>View plans in Billing →</a>
      </div> : config?.entitled === true && config?.schema_pending ? <div className="card">
        <h4>Permissions storage is provisioning</h4>
        <p className="dim">Database tables for permissions are not provisioned yet. Refresh after the migration completes.</p>
        <button type="button" className="ghost small" onClick={request.retry}>Check status</button>
      </div> : config?.entitled === true ? <>
        <div className="perm-line">
          {graphPicker(busy || !!issued)}
          <span className="dim">{config.unscoped_item_count} untagged items</span>
        </div>
        {graphsStatus !== 'ok' && <div className="card">
          {graphsStatus === 'loading'
            ? <p role="status" className="dim">Loading graphs…</p>
            : <p role="alert" className="error">Couldn’t load the graph list, so graph permissions can’t be changed.{' '}
              {onRetryGraphs && <button type="button" className="ghost small" onClick={onRetryGraphs}>Retry</button>}</p>}
        </div>}
        <div className={pending || message || error ? 'perm-feedback' : undefined}>
          {error && <p role="alert" className="error">{error}</p>}
          <p role="status">{pending ? 'Saving…' : message}</p>
        </div>
        {graphsStatus === 'ok' && graphCount === 0 && <div className="card">
          <p>No graphs yet. Space permissions and public endpoints are configured per graph — create a graph first.</p>
        </div>}
        {graphsStatus === 'ok' && graphCount > 0 && <>
          <fieldset disabled={busy || !!failure} className="perm-controls">
            <Rollout {...{ config, spaces, graphId, graphCount, otherGraphsHaveUntagged, mutate }}
              key={JSON.stringify([config.enabled, config.mode, config.default_space_id])} />
            <Spaces spaces={spaces} graphName={graphName} mutate={mutate} setIssued={setIssued} onSpaceDeleted={markSpaceDeleted} />
            <Assignment {...{ api: permRequest, orgId, spaces, graphId, graphName, version, mutate }} />
            <Grants spaces={spaces} grants={visibleGrants} members={members} mutate={mutate} onGrantRevoked={markGrantRevoked} />
            <PublicApi {...{ permRequest, orgId, graphId, graphName, spaces, mutate, issued, setIssued, version }}
              endpoints={visibleEndpoints} onEndpointRevoked={markEndpointRevoked} />
          </fieldset>
          <fieldset disabled={busy || !!failure} className="perm-controls">
            <Disclosure title={`Quarantine · ${config.pending_quarantine_count} pending writes`}>
              <Activity {...{ api: permRequest, orgId, version, mutate }} />
            </Disclosure>
            <Disclosure title="Audit log and shadow checks">
              <Activity api={permRequest} orgId={orgId} version={version} audit />
            </Disclosure>
          </fieldset>
        </>}
      </> : !loading && !failure && <p role="alert" className="error">Couldn’t read permissions.</p>}
  </section>
}

export function PermissionsPanel(props) {
  return <OrganizationPermissions key={props.orgId} {...props} />
}

// #17112: the one-time read-only public key is kept per organization, so a
// create in one organization never overwrites another one's undismissed key
// (#4429).
export function withIssuedKey(keysByOrg, orgId, next) {
  const existing = keysByOrg[orgId]
  const resolved = typeof next === 'function' ? next(existing ?? null) : next
  if (resolved && existing && existing.key_id !== resolved.key_id) return keysByOrg
  const keys = { ...keysByOrg }
  if (resolved) keys[orgId] = resolved
  else delete keys[orgId]
  return keys
}

function OrganizationPermissions({ graphs, members, orgId, issued, setIssued = () => {}, ...props }) {
  const [selection, setSelection] = useState(null)
  const [untaggedByGraph, setUntaggedByGraph] = useState(() => new Map())
  const rows = selectorGraphs(graphs)
  const graphCount = rows.length
  const graph = rows.find(g => g.graph_id === selection) || rows[0]
  const graphId = graph?.graph_id ?? null
  const graphName = graph ? graphLabel(graph) : 'Default graph'
  const otherGraphsHaveUntagged = [...untaggedByGraph].some(([id, count]) => id && id !== graphId && count > 0)
  const currentIssued = issued && issued.orgId === orgId ? issued : null
  function recordUntagged(id, count) {
    setUntaggedByGraph(previous => previous.get(id) === count ? previous : new Map(previous).set(id, count))
  }
  function saveIssued(next) {
    if (typeof next === 'function') {
      setIssued(existing => {
        const current = existing && existing.orgId === orgId ? existing : null
        const updated = next(current)
        return updated ? { ...updated, orgId } : null
      })
      return
    }
    setIssued(next ? { ...next, orgId } : null)
  }
  const graphPicker = disabled => rows.length ? <label>Graph
    <select value={graphId} disabled={disabled} onChange={e => setSelection(e.target.value)}>
      {rows.map(g => <option value={g.graph_id} key={g.graph_id}>{graphLabel(g)}</option>)}
    </select>
  </label> : <span>{graphName}</span>
  return <>
    {currentIssued && <section className="settings-home permissions" aria-label="Issued API key">
      <KeyReveal key={currentIssued.key_id || currentIssued.api_key} issued={currentIssued} dismiss={() => saveIssued(null)} />
    </section>}
    <GraphPermissions key={graphId} members={members || []} {...props}
      {...{ orgId, graphId, graphName, graphPicker, graphCount, otherGraphsHaveUntagged, recordUntagged,
        issued: currentIssued, setIssued: saveIssued }} />
  </>
}
