// #16989: executed DOM tests for the optional "Start from your website" card.
import React from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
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
  test('valid URL seed shows the calm preview and opens the Business Spine', async () => {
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
    fireEvent.change(screen.getByLabelText(/Docs or pricing URL/i), {
      target: { value: 'acme.com/pricing' },
    })
    fireEvent.click(screen.getByRole('button', { name: /Map my website/i }))

    expect(screen.getByText(/Reading your website/i)).toBeTruthy()
    expect(fetchMock).toHaveBeenCalledTimes(1)
    const [url, init] = fetchMock.mock.calls[0]
    expect(url).toBe('/api/v1/onboarding/seed-website?org_id=org-1')
    expect(init.method).toBe('POST')
    expect(JSON.parse(init.body)).toEqual({
      url: 'https://acme.com',
      extra_urls: ['https://acme.com/pricing'],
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
        'We mapped 1 product, 2 customer segments, 3 pain points, and 4 features from your site. Looks right?',
      ),
    ).toBeTruthy())
    const cta = screen.getByRole('link', { name: /Open Business Spine/i })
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
      screen.getByText('We mapped 1 product, 1 customer segment, 0 pain points, 0 features, and 1 other item from your site. Looks right?'),
    ).toBeTruthy())
    const list = screen.getByRole('list', { name: 'Mapped items preview' })
    const journeyChip = list.querySelectorAll('li')[2]
    expect(journeyChip.textContent).toContain('User journey')
    expect(journeyChip.textContent).not.toContain('Customer segment')
    expect(journeyChip.textContent).toContain('Instant rollback workflow')
  })
})
