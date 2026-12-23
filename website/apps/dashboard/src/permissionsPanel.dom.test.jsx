import React from 'react'
import { afterEach, expect, test, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { PermissionsPanel, withIssuedKey } from './PermissionsPanel.jsx'
import './index.css'

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

const graphs = [{ graph_id: 'g_docs', kind: 'default', name: 'Docs' }, { graph_id: 'g_two', name: 'Second' }]
const endpoint = {
  key_id: 'key1', label: 'Product API', public_slug: 'product', graph_id: 'g_docs',
  allowed_scope_ids: ['docs'], query_url: 'https://api.premiselabs.co/v1/public/product/query',
}
const config = {
  org_id: 'org', entitled: true, tier: 'team', enabled: true, mode: 'shadow', default_space_id: 'team',
  unscoped_item_count: 12, pending_quarantine_count: 1,
  spaces: [
    { scope_id: 'docs', name: 'Public docs', preset: 'org_open', is_public_queryable: true, item_count: 42 },
    { scope_id: 'team', name: 'Internal', preset: 'team_scoped', is_public_queryable: false, item_count: 8 },
    { scope_id: 'restricted', name: 'Restricted finance', preset: 'restricted_exec_hr_finance', is_public_queryable: true },
  ],
  grants: [
    { grant_id: 'abc', principal_id: 'member-a', scope_id: 'team', grant_kind: 'owner', status: 'active' },
    { grant_id: 'old', principal_id: 'former', scope_id: 'team', grant_kind: 'owner', status: 'revoked' },
  ],
  public_endpoints: [endpoint, { ...endpoint, key_id: 'old', label: 'Old API', revoked_at: '2026-01-01' }],
}
const root = '/v1/permissions/'
const byLabel = label => screen.getByLabelText(label)
const button = name => screen.getByRole('button', { name })
const click = name => fireEvent.click(button(name))
const change = (label, value) => fireEvent.change(byLabel(label), { target: { value } })
const settle = () => waitFor(() => expect(button('Save settings').matches(':disabled')).toBe(false))

// App owns the one-time key (per organization) and the graph status; mirror
// that contract here.
function Panel({ graphsStatus = 'ok', orgId = 'org', ...props }) {
  const [keysByOrg, setKeysByOrg] = React.useState({})
  return <PermissionsPanel graphs={graphs} graphsStatus={graphsStatus} orgId={orgId}
    issued={keysByOrg[orgId] ?? null}
    setIssued={next => setKeysByOrg(prev => withIssuedKey(prev, orgId, next))}
    {...props} />
}

async function mount(respond, props = {}, readConfig = () => config) {
  const api = vi.fn(async (path, options = {}) => {
    if (!path.startsWith(root)) throw Error('Unexpected path ' + path)
    const route = path.slice(root.length)
    const body = options.body && JSON.parse(options.body)
    if (route === 'config' || route.startsWith('config?')) {
      if (!options.method) return readConfig(route)
    }
    return respond?.(route, body, options.method)
  })
  render(<Panel api={api} {...props} />)
  await screen.findByText('Product API')
  return api
}

test.each([{ status: 404 }, { status: 501 }, { status: 503, upstreamStatus: 501 }])(
  'unsupported config %j leaves no controls or banner', async failure => {
    const api = vi.fn().mockRejectedValue(failure)
    const { container } = render(<PermissionsPanel api={api} issued={null} setIssued={() => {}} />)
    await act(async () => { await api.mock.results[0].value.catch(() => {}) })
    expect(container.childElementCount).toBe(0)
    expect(api).toHaveBeenCalledExactlyOnceWith(root + 'config', expect.anything())
  })

test('Builder gets only an upgrade link and no follow-up requests', async () => {
  const api = vi.fn().mockResolvedValue({ ...config, entitled: false, tier: 'pro' })
  const onBilling = vi.fn()
  render(<PermissionsPanel api={api} onBilling={onBilling} issued={null} setIssued={() => {}} />)
  await screen.findByText(/Upgrade to Team or Enterprise/)
  expect(screen.queryByRole('button')).toBeNull()
  expect(screen.queryByRole('switch')).toBeNull()
  expect(screen.queryByText('Product API')).toBeNull()
  fireEvent.click(screen.getByRole('link', { name: /Billing/ }))
  expect(onBilling).toHaveBeenCalledOnce()
  expect(api).toHaveBeenCalledOnce()
})

test('an ordinary 503 has a retry and a different organization never gets controls', async () => {
  const api = vi.fn().mockRejectedValueOnce(Object.assign(Error('Offline'), { status: 503 }))
    .mockResolvedValue(config)
  render(<Panel api={api} orgId="different" />)
  await screen.findByText(/Offline/)
  click('Retry')
  await screen.findByText(/another organization/)
  expect(screen.queryByRole('switch')).toBeNull()
  expect(screen.queryByText('Public docs')).toBeNull()
})

test('a graph list that is loading or failed keeps graph-scoped writes off and offers a retry', async () => {
  const api = vi.fn().mockResolvedValue(config)
  const onRetryGraphs = vi.fn()
  const { rerender } = render(<Panel api={api} graphs={[]} graphsStatus="loading" onRetryGraphs={onRetryGraphs} />)
  await screen.findByText('Loading graphs…')
  expect(screen.queryByRole('button', { name: 'Save settings' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Create space' })).toBeNull()
  expect(api.mock.calls.every(([, options]) => !options?.method)).toBe(true)

  rerender(<Panel api={api} graphs={[]} graphsStatus="error" onRetryGraphs={onRetryGraphs} />)
  await screen.findByText(/Couldn’t load the graph list/)
  fireEvent.click(button('Retry'))
  expect(onRetryGraphs).toHaveBeenCalledOnce()
  expect(screen.queryByRole('button', { name: 'Save settings' })).toBeNull()
})

test('Team sees active records, a warning before enforcement, and a consistent mode and switch', async () => {
  const api = await mount()
  expect(screen.getByText('42 items in Docs')).toBeTruthy()
  expect(screen.getByText('Org Open', { selector: '.badge' })).toBeTruthy()
  expect(screen.getByText('member-a')).toBeTruthy()
  expect(screen.queryByText('former')).toBeNull()
  expect(screen.queryByText('Old API')).toBeNull()
  expect(screen.getByText(endpoint.query_url)).toBeTruthy()
  expect(byLabel('Rollout mode').value).toBe('shadow')
  expect(screen.queryByRole('alert')).toBeNull()
  change('Rollout mode', 'enforce')
  expect(screen.getByRole('alert').textContent).toMatch(/Unscoped items are hidden in Enforce mode/)
  change('Default space', 'docs')
  fireEvent.click(byLabel('Confirm organization-wide enforcement'))
  await act(async () => { click('Save settings') })
  expect(api).toHaveBeenCalledWith(root + 'config', {
    method: 'PUT', body: JSON.stringify({ org_id: 'org', enabled: true, mode: 'enforce', default_space_id: 'docs', graph_id: 'g_docs' }),
  })
  fireEvent.click(screen.getByRole('switch'))
  expect(byLabel('Rollout mode').value).toBe('off')
  expect(screen.queryByRole('alert')).toBeNull()
})

test.each([true, false])('enforcement requires confirmation for multiple graphs (visited another graph: %s)', async visitOther => {
  const api = await mount(null, {}, route => ({
    ...config, unscoped_item_count: route.includes('graph_id=g_two') ? 8 : 0,
  }))
  if (visitOther) {
    change('Graph', 'g_two')
    await screen.findByText('8 untagged items')
    change('Graph', 'g_docs')
  }
  await screen.findByText('0 untagged items')
  change('Rollout mode', 'enforce')
  const warning = screen.getByRole('alert').textContent
  expect(warning).toMatch(/organization-wide across all graphs/i)
  expect(warning).toMatch(visitOther ? /Other graphs also have untagged items/ : /Review untagged items in the other graphs/)
  const save = button('Save settings')
  expect(save.disabled).toBe(true)
  fireEvent.submit(save.form)
  expect(api.mock.calls.some(([, options]) => options.method === 'PUT')).toBe(false)

  fireEvent.click(byLabel('Confirm organization-wide enforcement'))
  expect(save.disabled).toBe(false)
  await act(async () => { click('Save settings') })
  expect(api).toHaveBeenCalledWith(root + 'config', {
    method: 'PUT', body: JSON.stringify({ org_id: 'org', enabled: true, mode: 'enforce', default_space_id: 'team', graph_id: 'g_docs' }),
  })
})

test('a single graph with no untagged items can enforce without confirmation', async () => {
  await mount(null, { graphs: graphs.slice(0, 1) }, () => ({ ...config, unscoped_item_count: 0 }))
  change('Rollout mode', 'enforce')
  expect(screen.queryByRole('alert')).toBeNull()
  expect(button('Save settings').disabled).toBe(false)
})

test('restricted spaces cannot be published, even after checking public on another preset', async () => {
  const api = await mount()
  change('Space ID', 'finance')
  change('Space name', 'Finance')
  change('Description', 'Invoices')
  const check = () => screen.getByRole('checkbox', { name: 'Public API Safe' })
  fireEvent.click(check())
  change('Preset', 'restricted_exec_hr_finance')
  expect(check().disabled).toBe(true)
  expect(check().checked).toBe(false)
  click('Create space')
  await screen.findByText('Space created.')
  expect(api).toHaveBeenCalledWith(root + 'spaces', { method: 'POST', body: JSON.stringify({
    org_id: 'org', scope_id: 'finance', name: 'Finance', preset: 'restricted_exec_hr_finance',
    description: 'Invoices', is_public_queryable: false,
  }) })
})

test('duplicate normalized space IDs are rejected client-side and schema_pending disables controls', async () => {
  const api = await mount()
  change('Space ID', 'DOCS')
  change('Space name', 'Duplicate Docs')
  click('Create space')
  await screen.findByText(/already exists/)
  expect(api).toHaveBeenCalledOnce()
  cleanup()

  const pendingApi = vi.fn()
    .mockResolvedValueOnce({ ...config, schema_pending: true })
    .mockResolvedValueOnce(config)
  render(<Panel api={pendingApi} />)
  await screen.findByText(/Permissions storage is provisioning/)
  expect(screen.queryByRole('switch')).toBeNull()
  expect(screen.queryByRole('button', { name: 'Save settings' })).toBeNull()
  click('Check status')
  await screen.findByText('Product API')
  expect(pendingApi).toHaveBeenCalledTimes(2)
})

test('backfill and explicit assignments use the selected graph and destination', async () => {
  const api = await mount(route => {
    if (route === 'backfill') return { assigned_count: 120, skipped_existing: 10 }
    if (route.startsWith('items/scopes?')) return { items: [{ item_id: 'doc1', scope_id: 'docs' }] }
  })
  change('Graph', 'g_two')
  await screen.findByText('Assign items · Second')
  expect(api).toHaveBeenCalledWith(root + 'config?org_id=org&graph_id=g_two', expect.anything())
  change('Destination space', 'team')
  click('Backfill untagged items')
  await screen.findByText(/Assigned 120 items. Skipped 10/)
  expect(api).toHaveBeenCalledWith(root + 'backfill', {
    method: 'POST', body: JSON.stringify({ org_id: 'org', graph_id: 'g_two', scope_id: 'team', overwrite: false }),
  })
  await settle()
  fireEvent.click(screen.getByText('View and assign individual items'))
  await screen.findByText('doc1')
  change('Filter items', 'docs')
  await screen.findByText('doc1')
  expect(api).toHaveBeenCalledWith(root + 'items/scopes?org_id=org&graph_id=g_two&scope_id=docs&limit=100', expect.anything())
  change('Item IDs, separated by commas', 'doc1, doc2')
  click('Assign to destination')
  await screen.findByText('Items assigned.')
  expect(api).toHaveBeenCalledWith(root + 'items/scopes', {
    method: 'POST', body: JSON.stringify({ org_id: 'org', graph_id: 'g_two', scope_id: 'team', item_ids: ['doc1', 'doc2'] }),
  })
})

test('add temporary member access and confirm grant revocation', async () => {
  const api = await mount(null, { members: [{ user_id: 'u1', email: 'member@example.org' }] })
  change('Member', 'u1')
  change('Grant space', 'team')
  change('Access type', 'jit')
  change('Expiry in hours (optional)', '3')
  click('Grant access')
  await settle()
  expect(api).toHaveBeenCalledWith(root + 'grants', { method: 'POST', body: JSON.stringify({
    org_id: 'org', principal_id: 'u1', scope_id: 'team', grant_kind: 'jit', ttl_seconds: 10800,
  }) })
  click(/Revoke access for member-a/)
  click('Confirm revoke')
  await screen.findByText('access for member-a to team removed.')
  expect(api).toHaveBeenCalledWith(root + 'grants/abc?org_id=org', expect.objectContaining({ method: 'DELETE' }))
})

test('only public spaces can be published, key is masked until revealed and shell example copies cleanly', async () => {
  const writeText = vi.fn().mockResolvedValue(undefined)
  vi.stubGlobal('navigator', { clipboard: { writeText } })
  const api = await mount(() => ({ key_id: 'k_news', public_slug: 'news', api_key: 'tk_once', query_url: 'https://api.premiselabs.co/v1/public/news/query' }))
  expect(screen.getByText(/without an API key while Enforce mode is active/)).toBeTruthy()
  expect(screen.queryByRole('checkbox', { name: 'Internal' })).toBeNull()
  expect(screen.queryByRole('checkbox', { name: 'Restricted finance' })).toBeNull()
  expect(button('Create public endpoint').disabled).toBe(true)
  change('Public slug', 'News')
  change('Endpoint label', 'News')
  fireEvent.click(screen.getByRole('checkbox', { name: 'Public docs' }))
  click('Create public endpoint')
  await screen.findByText(/Endpoint created\. Save your one-time API key above now\./)
  expect(document.activeElement?.className).toBe('perm-key')
  expect(byLabel('Graph').disabled).toBe(true)
  expect(screen.queryByText('tk_once')).toBeNull()
  click('Reveal key')
  expect(screen.getByText('tk_once')).toBeTruthy()
  expect(api).toHaveBeenCalledWith(root + 'public-endpoints', { method: 'POST', body: JSON.stringify({
    org_id: 'org', public_slug: 'news', label: 'News', graph_id: 'g_docs', allowed_scope_ids: ['docs'],
  }) })
  const curl = screen.getByText(/curl -X POST/).textContent
  expect(curl).toContain('https://api.premiselabs.co/v1/public/news/query')
  expect(curl).not.toContain('tk_once')
  await act(async () => { click('Copy key'); click('Copy curl') })
  expect(writeText.mock.calls).toEqual([['tk_once'], [curl]])
  click('I’ve saved the key')
  expect(screen.queryByText('tk_once')).toBeNull()
})

test('a failed copy reveals and selects the one-time key so the manual fallback is usable', async () => {
  const writeText = vi.fn().mockRejectedValue(new Error('denied'))
  vi.stubGlobal('navigator', { clipboard: { writeText } })
  await mount(() => ({ key_id: 'k_fail', public_slug: 'fail', api_key: 'tk_fail' }))
  change('Public slug', 'fail')
  change('Endpoint label', 'Fail')
  fireEvent.click(screen.getByRole('checkbox', { name: 'Public docs' }))
  click('Create public endpoint')
  await screen.findByRole('button', { name: 'Copy key' })
  expect(screen.queryByText('tk_fail')).toBeNull()
  await act(async () => { click('Copy key') })
  expect(screen.getByText('tk_fail')).toBeTruthy()
  expect(screen.getByText(/revealed and selected/)).toBeTruthy()
  expect(window.getSelection().toString()).toBe('tk_fail')
})

test('the issued key stays copyable when the graph changes and until dismissal', async () => {
  const writeText = vi.fn().mockResolvedValue(undefined)
  vi.stubGlobal('navigator', { clipboard: { writeText } })
  let finishHydration
  const hydratedConfig = new Promise(resolve => { finishHydration = resolve })
  const api = vi.fn(async (path, options) => {
    if (options.method === 'POST') return { key_id: 'k_late', public_slug: 'late', api_key: 'tk_late' }
    return path.includes('graph_id=g_docs') ? hydratedConfig : config
  })
  const { rerender } = render(<Panel api={api} graphs={[graphs[1]]} />)
  await screen.findByText('Product API')
  change('Public slug', 'late')
  change('Endpoint label', 'Late')
  fireEvent.click(screen.getByRole('checkbox', { name: 'Public docs' }))
  click('Create public endpoint')
  await screen.findByRole('button', { name: 'Copy key' })
  expect(button('Copy key').disabled).toBe(false)

  rerender(<Panel api={api} graphs={graphs} />)
  expect(button('Copy key').disabled).toBe(false)
  await act(async () => { finishHydration(config) })
  expect(button('Copy key').disabled).toBe(false)
  expect(byLabel('Graph').disabled).toBe(true)
  await act(async () => { click('Copy key') })
  expect(writeText).toHaveBeenCalledExactlyOnceWith('tk_late')
  click('I’ve saved the key')
  expect(screen.queryByRole('button', { name: 'Copy key' })).toBeNull()
  expect(byLabel('Graph').disabled).toBe(false)
})

test('a known-empty graph list shows no write controls', async () => {
  const api = vi.fn().mockResolvedValue(config)
  render(<Panel api={api} graphs={[]} graphsStatus="ok" />)
  await screen.findByText(/No graphs yet/)
  expect(screen.queryByRole('button', { name: 'Save settings' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Create space' })).toBeNull()
  expect(api.mock.calls.every(([, options]) => !options?.method)).toBe(true)
})

test('the issued key survives leaving Settings and stays until dismissed', async () => {
  vi.stubGlobal('navigator', { clipboard: { writeText: vi.fn() } })
  const api = vi.fn(async (path, options) => {
    if (options.method === 'POST') return { key_id: 'k_tab', public_slug: 'tabs', api_key: 'tk_tab' }
    return config
  })
  function AppLike() {
    const [issued, setIssued] = React.useState(null)
    const [tab, setTab] = React.useState('settings')
    return <>
      <button type="button" onClick={() => setTab(t => t === 'settings' ? 'keys' : 'settings')}>Another tab</button>
      {tab === 'settings' && <PermissionsPanel api={api} graphs={graphs} graphsStatus="ok" orgId="org"
        issued={issued} setIssued={setIssued} />}
    </>
  }
  render(<AppLike />)
  await screen.findByText('Product API')
  change('Public slug', 'tabs')
  change('Endpoint label', 'Tabs')
  fireEvent.click(screen.getByRole('checkbox', { name: 'Public docs' }))
  click('Create public endpoint')
  await screen.findByRole('button', { name: 'Copy key' })

  fireEvent.click(button('Another tab'))
  expect(screen.queryByRole('button', { name: 'Copy key' })).toBeNull()
  fireEvent.click(button('Another tab'))
  await screen.findByRole('button', { name: 'Copy key' })
  click('Reveal key')
  expect(screen.getByText('tk_tab')).toBeTruthy()
  click('I’ve saved the key')
  expect(screen.queryByRole('button', { name: 'Copy key' })).toBeNull()
})

test('an issued key stays visible while the graph list is loading or failed', async () => {
  vi.stubGlobal('navigator', { clipboard: { writeText: vi.fn() } })
  const api = vi.fn(async (path, options) => {
    if (options.method === 'POST') return { key_id: 'k_gate', public_slug: 'gate', api_key: 'tk_gate' }
    return config
  })
  const { rerender } = render(<Panel api={api} />)
  await screen.findByText('Product API')
  change('Public slug', 'gate')
  change('Endpoint label', 'Gate')
  fireEvent.click(screen.getByRole('checkbox', { name: 'Public docs' }))
  click('Create public endpoint')
  await screen.findByRole('button', { name: 'Copy key' })

  rerender(<Panel api={api} graphs={[]} graphsStatus="loading" />)
  await screen.findByText('Loading graphs…')
  expect(button('Copy key').disabled).toBe(false)
  rerender(<Panel api={api} graphs={[]} graphsStatus="error" onRetryGraphs={vi.fn()} />)
  await screen.findByText(/Couldn’t load the graph list/)
  expect(button('Copy key').disabled).toBe(false)
  click('Reveal key')
  expect(screen.getByText('tk_gate')).toBeTruthy()
})

test('an issued key is scoped to its organization and another organization keeps its own', async () => {
  vi.stubGlobal('navigator', { clipboard: { writeText: vi.fn() } })
  const api = vi.fn(async (path, options) => {
    if (options.method === 'POST') {
      const body = JSON.parse(options.body)
      return { key_id: 'k_' + body.public_slug, public_slug: body.public_slug, api_key: 'tk_' + body.public_slug }
    }
    return { ...config, org_id: path.includes('org_id=other') ? 'other' : 'org' }
  })
  const { rerender } = render(<Panel api={api} orgId="org" />)
  await screen.findByText('Product API')
  change('Public slug', 'one')
  change('Endpoint label', 'One')
  fireEvent.click(screen.getByRole('checkbox', { name: 'Public docs' }))
  click('Create public endpoint')
  await screen.findByRole('button', { name: 'Copy key' })
  click('Reveal key')
  expect(screen.getByText('tk_one')).toBeTruthy()

  rerender(<Panel api={api} orgId="other" />)
  await screen.findByText('Product API')
  expect(screen.queryByRole('button', { name: 'Copy key' })).toBeNull()
  change('Public slug', 'two')
  change('Endpoint label', 'Two')
  fireEvent.click(screen.getByRole('checkbox', { name: 'Public docs' }))
  click('Create public endpoint')
  await screen.findByRole('button', { name: 'Copy key' })
  click('Reveal key')
  expect(screen.getByText('tk_two')).toBeTruthy()

  rerender(<Panel api={api} orgId="org" />)
  await screen.findByText('Product API')
  click('Reveal key')
  expect(screen.getByText('tk_one')).toBeTruthy()
})

test('test queries stay on the permissions route and show the server’s scope verdict', async () => {
  const api = await mount(() => ({ results: [{ text: 'A public result' }], count: 1, scope_enforced: true }))
  const card = within(screen.getByRole('group', { name: 'product' }))
  change('Test Public Query', 'What is new?')
  fireEvent.click(card.getByRole('button', { name: 'Run' }))
  await card.findByText('Scope enforced')
  expect(card.getByText(/A public result/)).toBeTruthy()
  expect(api).toHaveBeenCalledWith(root + 'public-endpoints/product/test',
    { method: 'POST', body: JSON.stringify({ org_id: 'org', query: 'What is new?', limit: 5 }) })
})

test('a failed refresh keeps the one-time key copyable and blocks stale writes until retry', async () => {
  const api = vi.fn().mockResolvedValueOnce(config)
    .mockResolvedValueOnce({ key_id: 'k_keep', public_slug: 'new', api_key: 'tk_keep' })
    .mockRejectedValueOnce(Error('Refresh failed'))
    .mockResolvedValue(config)
  render(<Panel api={api} />)
  await screen.findByText('Product API')
  change('Public slug', 'new')
  change('Endpoint label', 'New')
  fireEvent.click(screen.getByRole('checkbox', { name: 'Public docs' }))
  click('Create public endpoint')
  await screen.findByText(/Refresh failed/)
  expect(button('Copy key').matches(':disabled')).toBe(false)
  click('Reveal key')
  expect(screen.getByText('tk_keep')).toBeTruthy()
  expect(button('Save settings').matches(':disabled')).toBe(true)
  click('Retry')
  await settle()
  expect(screen.getByText('tk_keep')).toBeTruthy()
  click('I’ve saved the key')
  change('Graph', 'g_two')
  await screen.findByText('Assign items · Second')
  expect(screen.queryByText('tk_keep')).toBeNull()
})

test('deletion can be cancelled and endpoint revocation uses the key ID', async () => {
  const api = await mount()
  click('Delete Internal')
  click('Cancel')
  expect(api).toHaveBeenCalledOnce()
  click('Revoke product')
  click('Confirm revoke')
  await screen.findByText('product removed.')
  expect(api).toHaveBeenCalledWith(root + 'public-endpoints/key1?org_id=org', expect.objectContaining({ method: 'DELETE' }))
})

test('approve pending writes and filter audit events', async () => {
  let pending = true
  const api = await mount(route => {
    if (route === 'quarantine?org_id=org&status=pending') return { items: pending ? [{ id: 'q1', item_id: 'write1' }] : [] }
    if (route === 'quarantine/q1/decision') pending = false
    if (route.startsWith('audit?')) return { events: [{ event_type: 'policy_shadow_would_deny', reason: 'Missing access' }] }
  })
  fireEvent.click(screen.getByText(/Quarantine ·/))
  await screen.findByText('write1')
  click('Approve')
  await screen.findByText('No pending writes.')
  expect(api).toHaveBeenCalledWith(root + 'quarantine/q1/decision',
    { method: 'POST', body: JSON.stringify({ org_id: 'org', decision: 'approve' }) })
  fireEvent.click(screen.getByText('Audit log and shadow checks'))
  await screen.findByText('Missing access')
  for (const type of ['policy_shadow_would_deny', 'policy_denied']) {
    change('Audit events', type)
    await screen.findByText('Missing access')
    expect(api).toHaveBeenCalledWith(root + 'audit?org_id=org&limit=50&event_type=' + type, expect.anything())
  }
})

test('restricted space never displays Public API Safe badge and deleted default space submits null', async () => {
  let spaces = [...config.spaces]
  const api = await mount((route, body, method) => {
    if (method === 'DELETE' && route.startsWith('spaces/docs')) {
      spaces = spaces.filter(s => s.scope_id !== 'docs')
      return null
    }
    return undefined
  }, {}, () => ({ ...config, default_space_id: 'team', spaces }))

  const restrictedRow = screen.getByText('Restricted finance', { selector: 'strong' }).closest('.perm-row')
  expect(within(restrictedRow).queryByText('Public API Safe')).toBeNull()
  const docsRow = screen.getByText('Public docs', { selector: 'strong' }).closest('.perm-row')
  expect(within(docsRow).getByText('Public API Safe')).toBeTruthy()

  change('Default space', 'docs')
  expect(byLabel('Default space').value).toBe('docs')
  click('Delete Public docs')
  click('Confirm delete')
  await screen.findByText('Public docs removed.')
  await settle()
  expect(byLabel('Default space').value).toBe('')
  await act(async () => { click('Save settings') })
  expect(api).toHaveBeenCalledWith(root + 'config', {
    method: 'PUT',
    body: JSON.stringify({ org_id: 'org', enabled: true, mode: 'shadow', default_space_id: null, graph_id: 'g_docs' }),
  })
})

test('secondary quarantine and audit reads reject foreign organization payloads', async () => {
  const api = await mount(route => {
    if (route.startsWith('quarantine?')) return { org_id: 'foreign-org', items: [{ id: 'q_foreign', item_id: 'secret_item' }] }
    if (route.startsWith('audit?')) return { org_id: 'foreign-org', events: [{ event_type: 'policy_denied', reason: 'Foreign secret' }] }
  })
  fireEvent.click(screen.getByText(/Quarantine ·/))
  await screen.findByText(/Activity loaded for another organization/)
  expect(screen.queryByText('secret_item')).toBeNull()
  expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull()

  fireEvent.click(screen.getByText('Audit log and shadow checks'))
  await waitFor(() => expect(screen.getAllByText(/Activity loaded for another organization/)).toHaveLength(2))
  expect(api.mock.calls.some(([url]) => url.startsWith(root + 'audit?'))).toBe(true)
  expect(screen.queryByText('Foreign secret')).toBeNull()
  expect(api.mock.calls.some(([url]) => url.includes('decision'))).toBe(false)
})

test('leaving and returning to Settings keeps an in-flight create locked and prevents overlapping submits', async () => {
  let finishCreate
  const pendingPost = new Promise(resolve => { finishCreate = resolve })
  let postCount = 0
  let issuedByOrg = {}
  const api = vi.fn(async (path, options = {}) => {
    if (options.method === 'POST' && path.endsWith('public-endpoints')) {
      postCount += 1
      return pendingPost
    }
    return { ...config, org_id: 'org-inflight' }
  })
  const renderPanel = (rerenderFn) => {
    const el = <PermissionsPanel
      api={api} graphs={graphs} graphsStatus="ok" orgId="org-inflight"
      issued={issuedByOrg['org-inflight'] ?? null}
      setIssued={next => { issuedByOrg = withIssuedKey(issuedByOrg, 'org-inflight', next) }}
    />
    return rerenderFn ? rerenderFn(el) : render(el)
  }
  const view = renderPanel()
  await screen.findByText('Product API')
  change('Public slug', 'first')
  change('Endpoint label', 'First')
  fireEvent.click(screen.getByRole('checkbox', { name: 'Public docs' }))
  click('Create public endpoint')
  expect(postCount).toBe(1)

  view.unmount()
  const remounted = renderPanel()
  await screen.findByText('Product API')
  expect(button('Create public endpoint').matches(':disabled')).toBe(true)
  expect(screen.getByText('Saving…')).toBeTruthy()

  await act(async () => { finishCreate({ key_id: 'k_first', public_slug: 'first', api_key: 'tk_first' }) })
  renderPanel(remounted.rerender)
  await screen.findByRole('button', { name: 'Reveal key' })
  expect(screen.queryByText('tk_first')).toBeNull()
  expect(postCount).toBe(1)
})

test('deleting an endpoint’s only published space clears its revoked one-time key banner', async () => {
  let spaces = [...config.spaces]
  let endpoints = [...config.public_endpoints]
  const api = await mount((route, body, method) => {
    if (method === 'POST' && route === 'public-endpoints') {
      const created = { key_id: 'k_only', public_slug: 'only', label: 'Only', api_key: 'tk_only', graph_id: 'g_docs', allowed_scope_ids: ['docs'], query_url: 'https://api.premiselabs.co/v1/public/only/query' }
      endpoints = [...endpoints, created]
      return created
    }
    if (method === 'DELETE' && route.startsWith('spaces/docs')) {
      spaces = spaces.filter(s => s.scope_id !== 'docs')
      endpoints = endpoints.filter(ep => ep.key_id !== 'k_only')
      return null
    }
    return undefined
  }, {}, () => ({ ...config, spaces, public_endpoints: endpoints }))

  change('Public slug', 'only')
  change('Endpoint label', 'Only')
  fireEvent.click(screen.getByRole('checkbox', { name: 'Public docs' }))
  click('Create public endpoint')
  await screen.findByRole('button', { name: 'Copy key' })
  await screen.findByText('Only')
  await settle()

  click('Delete Public docs')
  click('Confirm delete')
  await waitFor(() => expect(screen.queryByRole('button', { name: 'Copy key' })).toBeNull())
  expect(api.mock.calls.some(([url, opts]) => url.startsWith(root + 'spaces/docs') && opts.method === 'DELETE')).toBe(true)
})

test('deleting an endpoint’s only space clears its key even when refresh fails, and omitted revoked endpoints clear after refresh', async () => {
  let failConfig = false
  let endpoints = [...config.public_endpoints]
  const api = await mount((route, body, method) => {
    if (method === 'POST' && route === 'public-endpoints') {
      const created = { key_id: 'k_failref', public_slug: 'failref', label: 'FailRef', api_key: 'tk_failref', graph_id: 'g_docs', allowed_scope_ids: ['docs'], query_url: 'https://api.premiselabs.co/v1/public/failref/query' }
      endpoints = [...endpoints, created]
      return created
    }
    if (method === 'DELETE' && route.startsWith('spaces/docs')) {
      failConfig = true
      return null
    }
    return undefined
  }, {}, () => {
    if (failConfig) throw Object.assign(Error('Refresh failed'), { status: 503 })
    return { ...config, public_endpoints: endpoints }
  })

  change('Public slug', 'failref')
  change('Endpoint label', 'FailRef')
  fireEvent.click(screen.getByRole('checkbox', { name: 'Public docs' }))
  click('Create public endpoint')
  await screen.findByRole('button', { name: 'Copy key' })
  await screen.findByText('FailRef')

  click('Delete Public docs')
  click('Confirm delete')
  await screen.findByText(/Refresh failed/)
  expect(screen.queryByRole('button', { name: 'Copy key' })).toBeNull()
  cleanup()

  // Revoked endpoint omitted from a later config snapshot (space still intact) also clears the key.
  let omitCreated = false
  let liveEndpoints = [...config.public_endpoints]
  await mount((route, body, method) => {
    if (method === 'POST' && route === 'public-endpoints') {
      const created = { key_id: 'k_omit', public_slug: 'omit', label: 'Omit', api_key: 'tk_omit', graph_id: 'g_docs', allowed_scope_ids: ['docs'], query_url: 'https://api.premiselabs.co/v1/public/omit/query' }
      liveEndpoints = [...liveEndpoints, created]
      return created
    }
    if (method === 'PUT' && route === 'config') {
      omitCreated = true
      return { ...config }
    }
    return undefined
  }, {}, () => ({
    ...config,
    public_endpoints: omitCreated ? config.public_endpoints : liveEndpoints,
  }))

  change('Public slug', 'omit')
  change('Endpoint label', 'Omit')
  fireEvent.click(screen.getByRole('checkbox', { name: 'Public docs' }))
  click('Create public endpoint')
  await screen.findByRole('button', { name: 'Copy key' })
  await screen.findByText('Omit')
  await act(async () => { click('Save settings') })
  await waitFor(() => expect(screen.queryByRole('button', { name: 'Copy key' })).toBeNull())
})

test('dismissing a two-space key while deleting one of its spaces never restores the key', async () => {
  let finishDelete
  const pendingDelete = new Promise(resolve => { finishDelete = resolve })
  const twoPublic = [
    ...config.spaces,
    { scope_id: 'changelog', name: 'Changelog', preset: 'org_open', is_public_queryable: true, item_count: 5 },
  ]
  let spaces = [...twoPublic]
  let endpoints = [...config.public_endpoints]
  await mount((route, body, method) => {
    if (method === 'POST' && route === 'public-endpoints') {
      const created = { key_id: 'k_two', public_slug: 'two', label: 'Two', api_key: 'tk_two', graph_id: 'g_docs', allowed_scope_ids: ['docs', 'changelog'], query_url: 'https://api.premiselabs.co/v1/public/two/query' }
      endpoints = [...endpoints, created]
      return created
    }
    if (method === 'DELETE' && route.startsWith('spaces/docs')) {
      return pendingDelete.then(() => {
        spaces = spaces.filter(s => s.scope_id !== 'docs')
        return null
      })
    }
    return undefined
  }, {}, () => ({ ...config, spaces, public_endpoints: endpoints }))

  change('Public slug', 'two')
  change('Endpoint label', 'Two')
  fireEvent.click(screen.getByRole('checkbox', { name: 'Public docs' }))
  fireEvent.click(screen.getByRole('checkbox', { name: 'Changelog' }))
  click('Create public endpoint')
  await screen.findByRole('button', { name: 'Copy key' })
  await screen.findByText('Two')
  await waitFor(() => expect(screen.getByRole('button', { name: 'Delete Public docs' }).disabled).toBe(false))

  click('Delete Public docs')
  click('Confirm delete')
  click('I’ve saved the key')
  expect(screen.queryByRole('button', { name: 'Copy key' })).toBeNull()

  await act(async () => { finishDelete() })
  await screen.findByText('Public docs removed.')
  expect(screen.queryByRole('button', { name: 'Copy key' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Reveal key' })).toBeNull()
})

test('deleting a space clears item filter and never restores prior selections when recreated with the same ID', async () => {
  let spaces = [
    ...config.spaces,
    { scope_id: 'changelog', name: 'Changelog', preset: 'org_open', is_public_queryable: true, item_count: 5 },
  ]
  const api = await mount((route, body, method) => {
    if (route.startsWith('items/scopes?')) {
      if (route.includes('scope_id=docs')) return { items: [{ item_id: 'doc_only', scope_id: 'docs' }] }
      return { items: [{ item_id: 'team_surviving', scope_id: 'team' }] }
    }
    if (method === 'DELETE' && route.startsWith('spaces/docs')) {
      spaces = spaces.filter(s => s.scope_id !== 'docs')
      return null
    }
    if (method === 'POST' && route === 'spaces') {
      spaces = [...spaces, { ...body, item_count: 0 }]
      return body
    }
    return undefined
  }, {}, () => ({ ...config, spaces }))

  fireEvent.click(screen.getByText('View and assign individual items'))
  await screen.findByText('team_surviving')
  change('Filter items', 'docs')
  await screen.findByText('doc_only')
  change('Destination space', 'docs')
  change('Default space', 'docs')
  fireEvent.click(screen.getByRole('checkbox', { name: 'Public docs' }))
  expect(screen.getByRole('checkbox', { name: 'Public docs' }).checked).toBe(true)

  click('Delete Public docs')
  const callIndexBeforeDelete = api.mock.calls.length
  click('Confirm delete')
  await screen.findByText('Public docs removed.')
  await screen.findByText('team_surviving')
  const postDeleteCalls = api.mock.calls.slice(callIndexBeforeDelete).map(([url]) => url)
  expect(postDeleteCalls.some(url => url.includes('scope_id=docs'))).toBe(false)
  expect(byLabel('Filter items').value).toBe('')
  expect(byLabel('Destination space').value).toBe('')
  expect(byLabel('Default space').value).toBe('')

  change('Space ID', 'docs')
  change('Space name', 'Recreated docs')
  change('Preset', 'org_open')
  fireEvent.click(screen.getByRole('checkbox', { name: 'Public API Safe' }))
  click('Create space')
  await screen.findByText('Space created.')
  await screen.findByRole('checkbox', { name: 'Recreated docs' })
  expect(screen.getByRole('checkbox', { name: 'Recreated docs' }).checked).toBe(false)
  expect(byLabel('Filter items').value).toBe('')
  expect(byLabel('Destination space').value).toBe('')
  expect(byLabel('Default space').value).toBe('')
  expect(api.mock.calls.at(-1)[0]).not.toContain('scope_id=docs')
})

test('deleting a space clears all selections even when refresh fails and the same ID is recreated before retry', async () => {
  let failRefresh = false
  let spaces = [
    ...config.spaces,
    { scope_id: 'changelog', name: 'Changelog', preset: 'org_open', is_public_queryable: true, item_count: 5 },
  ]
  const api = await mount((route, body, method) => {
    if (route.startsWith('items/scopes?')) return { items: [{ item_id: 'team_item', scope_id: 'team' }] }
    if (method === 'DELETE' && route.startsWith('spaces/docs')) {
      failRefresh = true
      return null
    }
    return undefined
  }, {}, () => {
    if (failRefresh) throw Object.assign(Error('Refresh failed'), { status: 503 })
    return { ...config, spaces }
  })

  fireEvent.click(screen.getByText('View and assign individual items'))
  await screen.findByText('team_item')
  change('Filter items', 'docs')
  change('Destination space', 'docs')
  change('Default space', 'docs')
  fireEvent.click(screen.getByRole('checkbox', { name: 'Public docs' }))
  expect(screen.getByRole('checkbox', { name: 'Public docs' }).checked).toBe(true)

  click('Delete Public docs')
  const callIndexBeforeDelete = api.mock.calls.length
  click('Confirm delete')
  await screen.findByText(/Refresh failed/)
  const postDeleteItemCalls = api.mock.calls.slice(callIndexBeforeDelete).map(([url]) => url)
  expect(postDeleteItemCalls.some(url => url.includes('scope_id=docs'))).toBe(false)

  // Recreate "docs" externally with a new name and retry the failed config refresh.
  failRefresh = false
  spaces = [
    ...config.spaces.filter(s => s.scope_id !== 'docs'),
    { scope_id: 'docs', name: 'Replacement docs', preset: 'org_open', is_public_queryable: true, item_count: 0 },
    { scope_id: 'changelog', name: 'Changelog', preset: 'org_open', is_public_queryable: true, item_count: 5 },
  ]
  click('Retry')
  await screen.findByRole('checkbox', { name: 'Replacement docs' })
  expect(screen.getByRole('checkbox', { name: 'Replacement docs' }).checked).toBe(false)
  expect(byLabel('Filter items').value).toBe('')
  expect(byLabel('Destination space').value).toBe('')
  expect(byLabel('Default space').value).toBe('')
})

test('deleting a space discloses organization-wide impact and invalidates stale TestQuery results', async () => {
  let finishQuery
  const delayedQuery = new Promise(resolve => { finishQuery = resolve })
  let spaces = [
    ...config.spaces,
    { scope_id: 'news', name: 'News', preset: 'org_open', is_public_queryable: true, item_count: 3 },
  ]
  let endpoints = [{
    ...endpoint, allowed_scope_ids: ['docs', 'news'],
  }]
  await mount((route, body, method) => {
    if (route === 'public-endpoints/product/test') return delayedQuery
    if (method === 'DELETE' && route.startsWith('spaces/docs')) {
      spaces = spaces.filter(s => s.scope_id !== 'docs')
      endpoints = [{ ...endpoint, allowed_scope_ids: ['news'] }]
      return null
    }
    return undefined
  }, {}, () => ({ ...config, spaces, public_endpoints: endpoints }))

  expect(screen.getByText('42 items in Docs')).toBeTruthy()
  change('Test Public Query', 'secret docs')
  click('Run')

  click('Delete Public docs')
  expect(screen.getByText(/Removes this space and its assignments across all graphs/)).toBeTruthy()
  click('Confirm delete')
  await screen.findByText('Public docs removed.')

  await act(async () => { finishQuery({ results: [{ text: 'Deleted docs content' }], count: 1, scope_enforced: true }) })
  expect(screen.queryByText(/Deleted docs content/)).toBeNull()
  expect(screen.queryByText('Scope enforced')).toBeNull()
})

test.each(['completed', 'delayed'])('deleting a space invalidates %s TestQuery results even when config refresh returns 503', async timing => {
  let finishQuery
  const delayedQuery = new Promise(resolve => { finishQuery = resolve })
  let failRefresh = false
  const spaces = [
    ...config.spaces,
    { scope_id: 'news', name: 'News', preset: 'org_open', is_public_queryable: true, item_count: 3 },
  ]
  const endpoints = [{ ...endpoint, allowed_scope_ids: ['docs', 'news'] }]
  await mount((route, body, method) => {
    if (route === 'public-endpoints/product/test') {
      return timing === 'completed'
        ? Promise.resolve({ results: [{ text: 'Deleted docs content' }], count: 1, scope_enforced: true })
        : delayedQuery
    }
    if (method === 'DELETE' && route.startsWith('spaces/docs')) {
      failRefresh = true
      return null
    }
    return undefined
  }, {}, () => {
    if (failRefresh) throw Object.assign(Error('Refresh failed'), { status: 503 })
    return { ...config, spaces, public_endpoints: endpoints }
  })

  change('Test Public Query', 'secret docs')
  click('Run')
  if (timing === 'completed') await screen.findByText(/Deleted docs content/)

  click('Delete Public docs')
  click('Confirm delete')
  await screen.findByText(/Refresh failed/)

  if (timing === 'delayed') {
    await act(async () => { finishQuery({ results: [{ text: 'Deleted docs content' }], count: 1, scope_enforced: true }) })
  }
  expect(screen.queryByText(/Deleted docs content/)).toBeNull()
  expect(screen.queryByText('Scope enforced')).toBeNull()
})

test.each(['completed', 'delayed'])('revoking an endpoint invalidates %s TestQuery results even when config refresh returns 503', async timing => {
  let finishQuery
  const delayedQuery = new Promise(resolve => { finishQuery = resolve })
  let failRefresh = false
  await mount((route, body, method) => {
    if (route === 'public-endpoints/product/test') {
      return timing === 'completed'
        ? Promise.resolve({ results: [{ text: 'Revoked endpoint content' }], count: 1, scope_enforced: true })
        : delayedQuery
    }
    if (method === 'DELETE' && route.startsWith(`public-endpoints/${endpoint.key_id}`)) {
      failRefresh = true
      return null
    }
    return undefined
  }, {}, () => {
    if (failRefresh) throw Object.assign(Error('Refresh failed'), { status: 503 })
    return { ...config, public_endpoints: [endpoint] }
  })

  change('Test Public Query', 'secret docs')
  click('Run')
  if (timing === 'completed') await screen.findByText(/Revoked endpoint content/)

  click('Revoke product')
  click('Confirm revoke')
  await screen.findByText(/Refresh failed/)

  if (timing === 'delayed') {
    await act(async () => { finishQuery({ results: [{ text: 'Revoked endpoint content' }], count: 1, scope_enforced: true }) })
  }
  expect(screen.queryByText(/Revoked endpoint content/)).toBeNull()
  expect(screen.queryByText('Scope enforced')).toBeNull()
})

test('revoking a grant removes it immediately even when config refresh returns 503', async () => {
  let failRefresh = false
  await mount((route, body, method) => {
    if (method === 'DELETE' && route.startsWith('grants/grant-1')) {
      failRefresh = true
      return null
    }
    return undefined
  }, {}, () => {
    if (failRefresh) throw Object.assign(Error('Refresh failed'), { status: 503 })
    return {
      ...config,
      grants: [{ grant_id: 'grant-1', principal_id: 'member-a', scope_id: 'team', grant_kind: 'owner', status: 'active' }],
    }
  })

  expect(screen.getByText('member-a')).toBeTruthy()
  click('Revoke access for member-a to team')
  click('Confirm revoke')
  await screen.findByText(/Refresh failed/)
  expect(screen.queryByText('member-a')).toBeNull()
  expect(screen.getByText('No active grants.')).toBeTruthy()
})

test.each([
  ['space', 'spaces/docs', 'Delete Public docs', 'Confirm delete', () => screen.queryByRole('button', { name: 'Delete Public docs' })],
  ['endpoint', `public-endpoints/${endpoint.key_id}`, 'Revoke product', 'Confirm revoke', () => screen.queryByText('Product API')],
  ['grant', 'grants/grant-1', 'Revoke access for member-a to team', 'Confirm revoke', () => screen.queryByText('member-a')],
])('revoked %s stays hidden after leaving and reopening Settings mid-delete when refresh returns 503', async (_kind, deletePrefix, triggerLabel, confirmLabel, queryStale) => {
  let resolveDelete
  const pendingDelete = new Promise(resolve => { resolveDelete = resolve })
  let failRefresh = false
  let view
  const orgId = `org-tab-switch-${_kind}`
  const api = vi.fn((url, options = {}) => {
    const route = url.slice('/v1/permissions/'.length)
    const method = options.method || 'GET'
    if (route.startsWith('config')) {
      if (failRefresh) return Promise.reject(Object.assign(Error('Refresh failed'), { status: 503 }))
      return Promise.resolve({
        ...config,
        org_id: orgId,
        public_endpoints: [endpoint],
        grants: [{ grant_id: 'grant-1', principal_id: 'member-a', scope_id: 'team', grant_kind: 'owner', status: 'active' }],
      })
    }
    if (method === 'DELETE' && route.startsWith(deletePrefix)) return pendingDelete
    return Promise.resolve({})
  })
  const props = {
    api,
    orgId,
    graphs: [{ graph_id: 'g_docs', name: 'Docs', is_default: true }],
    graphsStatus: 'ok',
    members: [],
  }
  view = render(<PermissionsPanel {...props} />)
  await screen.findByText('Spaces')
  expect(queryStale()).toBeTruthy()

  click(triggerLabel)
  click(confirmLabel)

  // Leave and reopen Settings while the DELETE is still in flight.
  view.unmount()
  view = render(<PermissionsPanel {...props} />)
  await screen.findByText('Spaces')

  // Complete DELETE and fail the post-delete config refresh with 503.
  failRefresh = true
  await act(async () => { resolveDelete(null) })
  await screen.findByText(/Refresh failed/)
  expect(queryStale()).toBeNull()
  view.unmount()
})

test('changing rollout mode clears a stale public query preview', async () => {
  let mode = 'enforce'
  await mount((route, body, method) => {
    if (route === 'public-endpoints/product/test') {
      return { results: [{ text: 'Old scope result' }], count: 1, scope_enforced: true }
    }
    if (method === 'PUT' && route === 'config') {
      mode = body.mode
      return { ...config, mode }
    }
    return undefined
  }, {}, () => ({ ...config, mode }))

  change('Test Public Query', 'What is new?')
  const card = within(screen.getByRole('group', { name: 'product' }))
  fireEvent.click(card.getByRole('button', { name: 'Run' }))
  await card.findByText('Scope enforced')
  expect(screen.getByText(/Old scope result/)).toBeTruthy()

  change('Rollout mode', 'shadow')
  await act(async () => { click('Save settings') })
  await screen.findByText('Settings saved.')
  expect(screen.queryByText(/Old scope result/)).toBeNull()
  expect(screen.queryByText('Scope enforced')).toBeNull()
})
