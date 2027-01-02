// #16989: executed DOM tests for the optional "Start from your website" card.
import React from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { WebsiteSeedStep } from './WebsiteSeedStep.jsx'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

const PREVIEW = {
  seeded_pages: [{ url: 'https://acme.com/', title: 'Acme', source_id: 'src_1' }],
  counts: {
    products: 1, segments: 2, pain_points: 3, features: 4, other: 0, total_entities: 10,
  },
  entities: [],
  warnings: [],
  spine_path: '/map/spine',
}

function jsonResponse(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

describe('WebsiteSeedStep', () => {
  test('valid URL seed shows the calm preview and opens the Business Map', async () => {
    let resolveFetch
    const pending = new Promise((resolve) => { resolveFetch = resolve })
    const fetchMock = vi.fn()
      .mockImplementationOnce(() => pending)
      .mockResolvedValueOnce(jsonResponse({ job_id: 'job-1', status: 'completed', result: PREVIEW }, 200))
    const onOpenSpine = vi.fn()
    render(
      <WebsiteSeedStep
        orgId="org-1"
        fetchImpl={fetchMock}
        pollIntervalMs={0}
        onOpenSpine={onOpenSpine}
      />,
    )

    fireEvent.change(screen.getByLabelText(/Website URL/i), { target: { value: 'acme.com' } })
    expect(screen.getAllByRole('textbox')).toHaveLength(1)
    fireEvent.click(screen.getByRole('button', { name: /Map my website/i }))

    expect(screen.getByText(/Reading your website/i)).toBeTruthy()
    expect(fetchMock).toHaveBeenCalledTimes(1)
    const [url, init] = fetchMock.mock.calls[0]
    expect(url).toBe('/api/v1/onboarding/seed-website?org_id=org-1')
    expect(init.method).toBe('POST')
    expect(JSON.parse(init.body)).toEqual({
      url: 'https://acme.com',
      extra_urls: [],
      max_pages: 5,
    })

    resolveFetch(jsonResponse({
      job_id: 'job-1',
      status: 'started',
      status_url: '/v1/onboarding/seed-website/job-1',
    }, 202))
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2))
    const [pollUrl, pollInit] = fetchMock.mock.calls[1]
    expect(pollUrl).toBe('/api/v1/onboarding/seed-website/job-1?org_id=org-1')
    expect(pollInit.method).toBe('GET')
    await waitFor(() => expect(
      screen.getByText(
        'We mapped 1 product, 3 pain points, 4 features, and 2 customer segments from your site.',
      ),
    ).toBeTruthy())
    const cta = screen.getByRole('link', { name: /Open Business Map/i })
    expect(cta.getAttribute('href')).toBe('#/map/spine')
    fireEvent.click(cta)
    expect(onOpenSpine).toHaveBeenCalledTimes(1)
    expect(onOpenSpine.mock.calls[0][0]).toEqual(PREVIEW)
  })

  test('blocked URL shows an inline calm error with Retry and Skip', async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(jsonResponse({ error: 'raw internal', code: 'blocked_url' }, 422))
      .mockResolvedValueOnce(jsonResponse({
        job_id: 'job-2',
        status: 'started',
        status_url: '/v1/onboarding/seed-website/job-2',
      }, 202))
      .mockResolvedValueOnce(jsonResponse({ job_id: 'job-2', status: 'completed', result: PREVIEW }, 200))
    render(<WebsiteSeedStep orgId="org-1" fetchImpl={fetchMock} pollIntervalMs={0} />)

    fireEvent.change(screen.getByLabelText(/Website URL/i), { target: { value: 'http://127.0.0.1' } })
    fireEvent.click(screen.getByRole('button', { name: /Map my website/i }))

    const alert = await screen.findByRole('alert')
    expect(alert.textContent).toBe(
      'That address is not public. Enter your public website URL, or skip for now.',
    )
    expect(screen.getByRole('button', { name: /Retry/i })).toBeTruthy()
    expect(screen.getByRole('button', { name: /Skip for now/i })).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: /Retry/i }))
    await waitFor(() => expect(screen.getByText(/We mapped 1 product/i)).toBeTruthy())
    expect(fetchMock).toHaveBeenCalledTimes(3)
  })

  test('Skip for now bypasses the card cleanly without fetching', () => {
    const fetchMock = vi.fn()
    render(<WebsiteSeedStep orgId="org-1" fetchImpl={fetchMock} />)
    expect(screen.getByText('Start from your website')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: /Skip for now/i }))
    expect(screen.queryByText('Start from your website')).toBeNull()
    expect(fetchMock).not.toHaveBeenCalled()
  })

  test('pressing Enter submits the form and renders preview chips and warnings', async () => {
    const entities = Array.from({ length: 10 }, (_, idx) => ({
      id: `ent-${idx + 1}`,
      name: `Mapped Item ${idx + 1}`,
      bucket: idx === 0 ? 'products' : idx === 1 ? 'segments' : idx === 2 ? 'pain_points' : 'features',
    }))
    const previewWithDetails = {
      ...PREVIEW,
      entities,
      warnings: ['Skipped /blog because it returned no main content.'],
    }
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(jsonResponse({
        job_id: 'job-enter',
        status: 'started',
        status_url: '/v1/onboarding/seed-website/job-enter',
      }, 202))
      .mockResolvedValueOnce(jsonResponse({ job_id: 'job-enter', status: 'completed', result: previewWithDetails }, 200))
    const onSeeded = vi.fn()
    render(
      <WebsiteSeedStep
        orgId="org-1"
        fetchImpl={fetchMock}
        pollIntervalMs={0}
        showSkip={false}
        onSeeded={onSeeded}
      />,
    )
    expect(screen.queryByRole('button', { name: /Skip for now/i })).toBeNull()
    const input = screen.getByLabelText(/Website URL/i)
    fireEvent.change(input, { target: { value: 'https://acme.com' } })
    fireEvent.submit(input.closest('form'))

    await waitFor(() => expect(screen.getByRole('list', { name: 'Mapped items preview' })).toBeTruthy())
    expect(onSeeded).toHaveBeenCalledWith(previewWithDetails)
    expect(screen.getByText('Mapped Item 1')).toBeTruthy()
    expect(screen.getByText('Mapped Item 8')).toBeTruthy()
    expect(screen.queryByText('Mapped Item 9')).toBeNull()
    expect(screen.getByText('+2 more')).toBeTruthy()
    const notes = screen.getByRole('note', { name: 'Website read notes' })
    expect(notes.textContent).toContain('Skipped /blog because it returned no main content.')
  })

  test('Value Proposition card edits and confirms with its verbatim quote; Customer Segment is asked directly', async () => {
    const preview = {
      ...PREVIEW,
      proposals: {
        product: { id: 'prod-1', name: 'Acme Tools', source_url: 'https://acme.com/' },
        value_proposition: {
          id: 'vp-1',
          product_id: 'prod-1',
          text: 'Acme Tools helps operations teams fix Slow handoffs.',
          quote: 'Acme Tools helps operations teams fix Slow handoffs with one Shared workspace.',
          source_url: 'https://acme.com/',
        },
      },
    }
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(jsonResponse({ job_id: 'job-vp', status: 'started', status_url: '/v1/onboarding/seed-website/job-vp' }, 202))
      .mockResolvedValueOnce(jsonResponse({ job_id: 'job-vp', status: 'completed', result: preview }, 200))
      .mockResolvedValueOnce(jsonResponse({ from_id: 'prod-1', to_id: 'vp-1' }, 200))
      .mockResolvedValueOnce(jsonResponse({ entity_id: 'vp-1' }, 200))
      .mockResolvedValueOnce(jsonResponse({ entity_id: 'vp-1', status: 'live' }, 200))
      .mockResolvedValueOnce(jsonResponse({ to_id: 'seg-1' }, 200))
      .mockResolvedValueOnce(jsonResponse({ entity_id: 'seg-1', status: 'live' }, 200))
      .mockResolvedValueOnce(jsonResponse({ goal_id: 'goal-1' }, 200))
    render(<WebsiteSeedStep orgId="org-1" fetchImpl={fetchMock} pollIntervalMs={0} />)
    fireEvent.change(screen.getByLabelText(/Website URL/i), { target: { value: 'https://acme.com' } })
    fireEvent.click(screen.getByRole('button', { name: /Map my website/i }))

    await waitFor(() => expect(screen.getByLabelText('Value proposition')).toBeTruthy())
    expect(screen.getByText('Acme Tools')).toBeTruthy()
    expect(screen.getByText(
      'Acme Tools helps operations teams fix Slow handoffs with one Shared workspace.',
    )).toBeTruthy()
    const vpField = screen.getByLabelText('Value proposition')
    expect(vpField.value).toBe('Acme Tools helps operations teams fix Slow handoffs.')
    fireEvent.change(vpField, { target: { value: 'Fix slow handoffs in one shared workspace.' } })
    fireEvent.click(screen.getByRole('button', { name: 'Confirm' }))
    await waitFor(() => expect(screen.getByText('Added to your map.')).toBeTruthy())
    const linkCall = fetchMock.mock.calls[2]
    expect(linkCall[0]).toContain('/api/v1/relations/link')
    expect(JSON.parse(linkCall[1].body)).toEqual({
      from_id: 'prod-1',
      to_id: 'vp-1',
      predicate: 'realises',
      graph_id: null,
    })
    const patchCall = fetchMock.mock.calls[3]
    expect(patchCall[0]).toContain('/api/v1/sense-making/entities/vp-1')
    expect(patchCall[1].method).toBe('PATCH')
    expect(JSON.parse(patchCall[1].body)).toEqual({ name: 'Fix slow handoffs in one shared workspace.' })
    expect(fetchMock.mock.calls[4][0]).toContain('/api/v1/sense-making/entities/vp-1/promote')

    expect(screen.getByLabelText('Customer segment')).toBeTruthy()
    expect(screen.getByLabelText('First goal')).toBeTruthy()
    fireEvent.change(screen.getByLabelText('Customer segment'), { target: { value: 'Operations teams' } })
    fireEvent.change(screen.getByLabelText('First goal'), { target: { value: 'Launch the workspace' } })
    fireEvent.click(screen.getByRole('button', { name: /Add to my map/i }))
    await waitFor(() => expect(screen.getByText('Saved to your map.')).toBeTruthy())
    expect(fetchMock.mock.calls[5][0]).toContain('/api/v1/relations/link')
    expect(JSON.parse(fetchMock.mock.calls[5][1].body)).toEqual({
      from_id: 'prod-1',
      predicate: 'targets',
      draft_target: {
        layer: 'Object',
        kind: 'product-strategy:customerSegment',
        title: 'Operations teams',
      },
      graph_id: null,
    })
    expect(fetchMock.mock.calls[6][0]).toContain('/api/v1/sense-making/entities/seg-1/promote')
    expect(fetchMock.mock.calls[7][0]).toContain('/api/v1/sense-making/goals')
    expect(JSON.parse(fetchMock.mock.calls[7][1].body)).toEqual({ title: 'Launch the workspace' })
  })

  test('confirming a draft without a server product link does not link the canonical product', async () => {
    const preview = {
      ...PREVIEW,
      proposals: {
        product: { id: 'prod-1', name: 'Acme Tools', source_url: 'https://acme.com/' },
        value_proposition: {
          id: 'vp-1',
          text: 'Acme Tools helps operations teams fix Slow handoffs.',
          quote: 'Acme Tools helps operations teams fix Slow handoffs.',
          source_url: 'https://acme.com/',
        },
      },
    }
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(jsonResponse({ job_id: 'job-vp2', status: 'started', status_url: '/v1/onboarding/seed-website/job-vp2' }, 202))
      .mockResolvedValueOnce(jsonResponse({ job_id: 'job-vp2', status: 'completed', result: preview }, 200))
      .mockResolvedValueOnce(jsonResponse({ entity_id: 'vp-1' }, 200))
      .mockResolvedValueOnce(jsonResponse({ entity_id: 'vp-1', status: 'live' }, 200))
    render(<WebsiteSeedStep orgId="org-1" fetchImpl={fetchMock} pollIntervalMs={0} />)
    fireEvent.change(screen.getByLabelText(/Website URL/i), { target: { value: 'https://acme.com' } })
    fireEvent.click(screen.getByRole('button', { name: /Map my website/i }))

    await waitFor(() => expect(screen.getByLabelText('Value proposition')).toBeTruthy())
    fireEvent.click(screen.getByRole('button', { name: 'Confirm' }))
    await waitFor(() => expect(screen.getByText('Added to your map.')).toBeTruthy())
    const actions = fetchMock.mock.calls.map(([url]) => url)
    expect(actions.some((url) => url.includes('/api/v1/relations/link'))).toBe(false)
    expect(actions.some((url) => url.includes('/api/v1/sense-making/entities/vp-1/promote'))).toBe(true)
  })

  test('each supporting proposition can be confirmed or skipped after the primary', async () => {
    const preview = {
      ...PREVIEW,
      proposals: {
        value_proposition: { id: 'hero', text: 'Primary promise' },
        sub_propositions: [
          { id: 'support-a', text: 'Supporting promise A' },
          { id: 'support-b', text: 'Supporting promise B' },
        ],
      },
    }
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(jsonResponse({ job_id: 'job-vp', status: 'started', status_url: '/v1/onboarding/seed-website/job-vp' }, 202))
      .mockResolvedValueOnce(jsonResponse({ status: 'completed', result: preview }))
      .mockImplementation(async () => jsonResponse({}))
    render(<WebsiteSeedStep fetchImpl={fetchMock} pollIntervalMs={0} />)
    fireEvent.change(screen.getByLabelText(/Website URL/i), { target: { value: 'acme.com' } })
    fireEvent.click(screen.getByRole('button', { name: /Map my website/i }))

    function cardWith(value) {
      const field = screen.getAllByLabelText('Value proposition').find((input) => input.value === value)
      expect(field).toBeDefined()
      return within(field.closest('section'))
    }

    await screen.findByDisplayValue('Primary promise')
    fireEvent.click(cardWith('Primary promise').getByRole('button', { name: 'Confirm' }))
    await cardWith('Primary promise').findByText('Added to your map.')

    fireEvent.click(cardWith('Supporting promise A').getByRole('button', { name: 'Confirm' }))
    await cardWith('Supporting promise A').findByText('Added to your map.')
    fireEvent.click(cardWith('Supporting promise B').getByRole('button', { name: /Skip/ }))
    await waitFor(() => expect(screen.queryByDisplayValue('Supporting promise B')).toBeNull())

    const actions = fetchMock.mock.calls.map(([url]) => url)
    expect(actions).toContain('/api/v1/sense-making/entities/support-a/promote')
    expect(actions).toContain('/api/v1/sense-making/entities/support-b/retract')
  })

  test('Skip (don\'t add) dismisses the Value Proposition card but keeps the direct prompt', async () => {
    const preview = {
      ...PREVIEW,
      proposals: {
        value_proposition: {
          id: 'vp-2',
          text: 'A calmer way to start.',
          quote: 'A calmer way to start.',
          source_url: 'https://acme.com/',
        },
      },
    }
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(jsonResponse({ job_id: 'job-skip', status: 'started', status_url: '/v1/onboarding/seed-website/job-skip' }, 202))
      .mockResolvedValueOnce(jsonResponse({ job_id: 'job-skip', status: 'completed', result: preview }, 200))
      .mockResolvedValueOnce(jsonResponse({ entity_id: 'vp-2', status: 'archived' }, 200))
    render(<WebsiteSeedStep orgId="org-1" fetchImpl={fetchMock} pollIntervalMs={0} />)
    fireEvent.change(screen.getByLabelText(/Website URL/i), { target: { value: 'https://acme.com' } })
    fireEvent.click(screen.getByRole('button', { name: /Map my website/i }))

    await waitFor(() => expect(screen.getByLabelText('Value proposition')).toBeTruthy())
    fireEvent.click(screen.getByRole('button', { name: 'Skip (don\'t add)' }))
    await waitFor(() => expect(screen.queryByLabelText('Value proposition')).toBeNull())
    expect(screen.getByLabelText('Customer segment')).toBeTruthy()
    expect(fetchMock.mock.calls[2][0]).toContain('/api/v1/sense-making/entities/vp-2/retract')
  })

  test('renders humanized kind label for non-bucketed entities like userJourney', async () => {
    const previewWithJourney = {
      seeded_pages: [{ url: 'https://acme.com/', title: 'Acme', source_id: 'src_1' }],
      counts: {
        products: 1, segments: 1, pain_points: 0, features: 0, other: 1, total_entities: 3,
      },
      entities: [
        { id: 'e1', name: 'Acme Cloud', kind: 'product-strategy:product', bucket: 'products' },
        { id: 'e2', name: 'DevOps teams', kind: 'product-strategy:customerSegment', bucket: 'segments' },
        { id: 'e3', name: 'Instant rollback workflow', kind: 'product-strategy:userJourney', bucket: 'other' },
      ],
      warnings: [],
      spine_path: '/map/spine',
    }
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(jsonResponse({
        job_id: 'job-journey',
        status: 'started',
        status_url: '/v1/onboarding/seed-website/job-journey',
      }, 202))
      .mockResolvedValueOnce(jsonResponse({ job_id: 'job-journey', status: 'completed', result: previewWithJourney }, 200))
    render(<WebsiteSeedStep orgId="org-1" fetchImpl={fetchMock} pollIntervalMs={0} />)
    fireEvent.change(screen.getByLabelText(/Website URL/i), { target: { value: 'https://acme.com' } })
    fireEvent.click(screen.getByRole('button', { name: /Map my website/i }))

    await waitFor(() => expect(
      screen.getByText('We mapped 1 product, 1 customer segment, and 1 item from your site.'),
    ).toBeTruthy())
    const list = screen.getByRole('list', { name: 'Mapped items preview' })
    const journeyChip = list.querySelectorAll('li')[2]
    expect(journeyChip.textContent).toContain('User journey')
    expect(journeyChip.textContent).not.toContain('Customer segment')
    expect(journeyChip.textContent).toContain('Instant rollback workflow')
  })
})
