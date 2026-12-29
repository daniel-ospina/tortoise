import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, expect, test, vi } from 'vitest'
import { MapView } from './MapView.jsx'
import { ReconciliationInbox } from './sense-making-ui/ReconciliationInbox.jsx'
import { parseMapHash } from './workspaceRoute.js'

afterEach(cleanup)

function card(kind, extra = {}) {
  return {
    id: `item-${kind}`,
    kind,
    title: `Review ${kind}`,
    left: {
      label: 'Brief',
      value: 'Active',
      tier: 'T1',
      quote: 'Still active.  Keep the spacing.',
      url: 'https://example.org/brief',
      sourceDate: '2026-12-11T13:00:00Z',
    },
    right: {
      label: 'Call',
      value: 'Paused',
      quote: 'On hold until January.',
      url: 'javascript:alert(1)',
      independence: 'Shared source or identical copy',
    },
    capabilities: { can_write: true, can_promote: true, can_writeback: true },
    affected_count: 2,
    workspace_url: 'https://example.org/#/map/entity/a',
    ...extra,
  }
}

function show(items, props = {}) {
  const api = { getReconciliationInbox: vi.fn(async () => ({ items, total_open: items.length })) }
  const onVerdict = vi.fn(async () => ({ undo_id: 'receipt' }))
  render(<ReconciliationInbox api={api} onVerdict={onVerdict} {...props} />)
  return { api, onVerdict }
}

test('Map → Data Model exposes active graph packs and a scoped, shareable inbox with the existing Sync handler', async () => {
  const navigate = vi.fn()
  const packs = vi.fn()
  const writes = []
  const records = ['held', 'link', 'contradiction', 'unmerge', 'contested'].map((kind) => card(kind))
  records.push(card('drift', {
    entity_id: 'record-1', system_name: 'GitHub', reality_confidence: 0.38,
    last_synced_at: new Date(Date.now() - 7200000).toISOString(),
  }))
  const fetchImpl = vi.fn(async (url, init) => {
    const { pathname, searchParams } = new URL(url, 'https://example.org')
    if (init.method === 'POST') {
      writes.push([pathname, JSON.parse(init.body)])
      return Response.json({ reconverged: true, undo_id: 'proof' })
    }
    if (pathname === '/api/v1/reconciliation/inbox') {
      const kind = searchParams.get('kind')
      const group = records.filter((item) => !kind || item.kind === kind)
      const limit = searchParams.has('show_all') ? Infinity : Number(searchParams.get('limit'))
      return Response.json({ items: group.slice(0, limit), total_open: group.length, counts: { drift: 1 } })
    }
    return Response.json({ goals: [], decisions: [], items: [], kinds: [] })
  })
  render(<MapView
    orgId="team" graphs={[{ graph_id: 'dev', name: 'Development' }]}
    initialRoute={{ kind: 'data-model', graphId: 'dev' }}
    onNavigateHash={navigate} onOpenPacks={packs} fetchImpl={fetchImpl}
  />)
  fireEvent.click(screen.getByRole('button', { name: 'Manage packs' }))
  expect(packs).toHaveBeenCalledWith('dev', expect.any(HTMLElement))
  fireEvent.click(screen.getByRole('button', { name: 'Entity Reconciliation' }))
  const inbox = within(await screen.findByLabelText('Reconciliation inbox'))
  expect(await inbox.findAllByRole('article')).toHaveLength(5)
  const hash = navigate.mock.calls.at(-1)[0]
  expect(parseMapHash(hash)).toMatchObject({ kind: 'data-model', graphId: 'dev', view: 'reconciliation' })
  expect(fetchImpl.mock.calls.some(([url]) =>
    url === '/api/v1/reconciliation/inbox?org_id=team&graph_id=dev&limit=5')).toBe(true)
  fireEvent.click(inbox.getByRole('button', { name: 'Show all' }))
  expect(await inbox.findAllByRole('article')).toHaveLength(6)
  fireEvent.click(inbox.getByRole('button', { name: 'Canonical Drift' }))
  expect(await inbox.findAllByRole('article')).toHaveLength(1)
  expect(inbox.getByText('Reality confidence 38%')).toBeTruthy()
  expect(inbox.getByText(/Last synced 2h ago/)).toBeTruthy()
  fireEvent.click(inbox.getByRole('button', { name: 'Sync to GitHub' }))
  expect(await inbox.findByText('Synced to GitHub.')).toBeTruthy()
  expect(writes).toEqual([['/api/v1/sense-making/drift/record-1/writeback', { graph_id: 'dev' }]])
  fireEvent.click(await inbox.findByRole('button', { name: 'Snooze' }))
  fireEvent.click(await inbox.findByRole('button', { name: 'Unsnooze' }))
  await waitFor(() => expect(writes.slice(1)).toEqual([
    ['/api/v1/reconciliation/feedback', { graph_id: 'dev', id: 'item-drift', kind: 'drift', verdict: 'snooze' }],
    ['/api/v1/reconciliation/feedback', { graph_id: 'dev', id: 'item-drift', kind: 'drift', verdict: 'undo', undo_id: 'proof' }],
  ]))
  fireEvent.click(screen.getByRole('button', { name: 'Ontology & Packs' }))
  expect(screen.queryByLabelText('Reconciliation inbox')).toBeNull()
})

test('cards retain verbatim evidence, flag copies, restrict links and support keyboard navigation', async () => {
  show([card('contradiction'), card('link', { relation: 'IMPL' })])
  const [a, b] = await screen.findAllByRole('article')
  expect(within(a).getByLabelText('Brief').querySelector('blockquote').textContent).toBe('Still active.  Keep the spacing.')
  expect(within(a).getByLabelText('Call').textContent).toContain('On hold until January.')
  expect(a.querySelector('time').dateTime).toBe('2026-12-11T13:00:00Z')
  expect(within(a).getByText('High credibility')).toBeTruthy()
  expect(within(a).getByText('Shared source or identical copy')).toBeTruthy()
  expect(within(a).getByText('2 connected records')).toBeTruthy()
  expect(within(a).getAllByRole('link').map((link) => link.href)).toEqual([
    'https://example.org/brief', 'https://example.org/#/map/entity/a',
  ])
  expect(within(b).getByText(/first statement supports the second/)).toBeTruthy()
  a.focus()
  fireEvent.keyDown(a, { key: 'ArrowDown' })
  expect(document.activeElement).toBe(b)
  fireEvent.keyDown(b, { key: 'ArrowUp' })
  expect(document.activeElement).toBe(a)
})

test('ambiguous matches require an explicit choice and show evidence for that target', async () => {
  const { onVerdict } = show([card('held', {
    candidates: [
      { id: 'one', name: 'Group A', source: { independence: 'Shared origin' } },
      { id: 'two', name: 'Group B', source: { value: 'Group B', quote: 'B evidence' } },
    ],
  })])
  const merge = await screen.findByRole('button', { name: 'Merge' })
  expect(merge.disabled).toBe(true)
  expect(screen.queryByText('Shared origin')).toBeNull()
  fireEvent.change(screen.getByRole('combobox'), { target: { value: 'one' } })
  expect(screen.getAllByText('Shared origin')).toHaveLength(2)
  fireEvent.change(screen.getByRole('combobox'), { target: { value: 'two' } })
  expect(screen.queryByText('Shared origin')).toBeNull()
  expect(screen.getByText('B evidence')).toBeTruthy()
  fireEvent.click(merge)
  expect(onVerdict).toHaveBeenCalledWith({ id: 'item-held', kind: 'held', verdict: 'merge', target_id: 'two' })
  expect(await screen.findByRole('button', { name: 'Undo merge' })).toBeTruthy()
})

test.each([
  ['held', 'Keep Separate', 'keep_separate', 'Undo'],
  ['unmerge', 'Unmerge', 'unmerge', 'Undo unmerge'],
  ['contradiction', 'Accept', 'accept', 'Undo'],
  ['link', 'Accept', 'accept', 'Undo'],
  ['clarify', 'Accept', 'accept', 'Undo'],
  ['contested', 'Accept', 'accept', 'Undo'],
  ['contested', 'Keep Contested', 'keep_contested', 'Undo'],
  ['contested', 'Keep previous', 'reject', 'Undo'],
  ['drift', 'Dismiss', 'dismiss', 'Restore'],
  ['held', 'Snooze', 'snooze', 'Unsnooze'],
])('%s %s sends only identifiers, and reverses via its own receipt', async (kind, label, verdict, undo) => {
  const { onVerdict } = show([card(kind)])
  fireEvent.click(within(await screen.findByRole('article')).getByRole('button', { name: label }))
  fireEvent.click(await screen.findByRole('button', { name: undo }))
  expect(await screen.findByText('Action undone.')).toBeTruthy()
  expect(onVerdict.mock.calls.map(([body]) => JSON.parse(JSON.stringify(body)))).toEqual([
    { id: `item-${kind}`, kind, verdict },
    { id: `item-${kind}`, kind, verdict: 'undo', undo_id: 'receipt' },
  ])
})

test('denied actions fail closed and a rejected verdict keeps the card available', async () => {
  const onVerdict = vi.fn().mockRejectedValue(new Error('Rejected'))
  show([
    card('held', { capabilities: { can_write: false } }),
    card('drift', { capabilities: { can_write: true } }),
    card('contested', { capabilities: { can_write: true, can_promote: false } }),
  ], { onVerdict })
  const [held, drift, contested] = await screen.findAllByRole('article')
  expect(within(held).queryByRole('button')).toBeNull()
  expect(within(drift).getByRole('button', { name: /Sync to/ }).disabled).toBe(true)
  expect(within(contested).getByRole('button', { name: 'Accept' }).disabled).toBe(true)
  const snooze = within(drift).getByRole('button', { name: 'Snooze' })
  fireEvent.click(snooze)
  await waitFor(() => expect(snooze.disabled).toBe(false))
  expect(screen.queryByRole('button', { name: 'Unsnooze' })).toBeNull()
})

test('merge sends the survivor shown on a duplicate proposal', async () => {
  const { onVerdict } = show([card('held', { pair_ids: ['candidate', 'survivor'] })])
  fireEvent.click(await screen.findByRole('button', { name: 'Merge' }))
  expect(onVerdict).toHaveBeenCalledWith(expect.objectContaining({ target_id: 'survivor' }))
})

test('a second decision keeps the first undo action available', async () => {
  const onVerdict = vi.fn(async ({ id }) => ({ undo_id: id }))
  show([card('held'), card('link')], { onVerdict })
  const held = await screen.findByRole('article', { name: 'Review held' })
  fireEvent.click(within(held).getByRole('button', { name: 'Snooze' }))
  await screen.findByRole('button', { name: 'Unsnooze' })
  const link = await screen.findByRole('article', { name: 'Review link' })
  fireEvent.click(within(link).getByRole('button', { name: 'Dismiss' }))
  await screen.findByRole('button', { name: 'Restore' })
  fireEvent.click(screen.getByRole('button', { name: 'Unsnooze' }))
  await screen.findByText('Action undone.')
  expect(onVerdict).toHaveBeenLastCalledWith(expect.objectContaining({ undo_id: 'item-held' }))
  expect(screen.getByRole('button', { name: 'Restore' })).toBeTruthy()
})

test('a deferred item can be restored after a reload', async () => {
  const saved = { id: 'held-back', title: 'Review this change', kind: 'contested', verdict: 'dismiss', undoId: 'saved' }
  const api = { getReconciliationInbox: vi.fn(async () => ({ items: [], total_open: 0, deferred: [saved] })) }
  const { onVerdict } = show([], { api })
  fireEvent.click(await screen.findByRole('button', { name: 'Restore' }))
  expect(onVerdict).toHaveBeenCalledWith(expect.objectContaining({ id: 'held-back', verdict: 'undo', undo_id: 'saved' }))
})
