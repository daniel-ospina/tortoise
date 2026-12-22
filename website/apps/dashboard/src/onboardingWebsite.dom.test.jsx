import { act, cleanup, renderHook } from '@testing-library/react'
import { afterEach, expect, test, vi } from 'vitest'
import { startOnboardingWebsite, useOnboardingWebsite } from './onboardingWebsite.js'
import { SEED_POLL_INTERVAL_MS } from './websiteSeed.js'

const response = (data, status = 200) => new Response(JSON.stringify(data), { status })
const orgId = 'org-1'
const url = 'acme.example'
const path = '/api/v1/onboarding/seed-website'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  vi.useRealTimers()
  window.localStorage.clear()
})

test('one optional submission, then a map tab can finish by job ID without the URL or a second POST', async () => {
  vi.useFakeTimers()
  const fetch = vi.fn()
    .mockResolvedValueOnce(response({ job_id: 'job-1', status: 'started' }, 202))
    .mockResolvedValueOnce(response({ status: 'completed', result: { seeded_pages: [{ url }] } }))
  vi.stubGlobal('fetch', fetch)
  const setup = renderHook(() => useOnboardingWebsite(orgId))
  await startOnboardingWebsite({ orgId, url: ' ' })
  await startOnboardingWebsite({ orgId: '', url })
  expect(fetch).not.toHaveBeenCalled()
  expect(setup.result.current).toBe('idle')
  await act(async () => {
    await Promise.all([startOnboardingWebsite({ orgId, url }), startOnboardingWebsite({ orgId, url })])
  })
  expect(setup.result.current).toBe('loading')
  expect(fetch).toHaveBeenCalledTimes(1)
  expect(fetch.mock.calls[0][0]).toBe(`${path}?org_id=org-1`)
  expect(fetch.mock.calls[0][1].method).toBe('POST')
  expect(JSON.parse(fetch.mock.calls[0][1].body)).toEqual({
    url: 'https://acme.example', extra_urls: [], max_pages: 5,
  })
  setup.unmount()
  expect(JSON.stringify(window.localStorage)).not.toContain(url)
  const map = renderHook((id) => useOnboardingWebsite(id), { initialProps: 'other-org' })
  expect(map.result.current).toBe('idle')
  map.rerender(orgId)
  expect(map.result.current).toBe('loading')
  await act(() => vi.advanceTimersByTimeAsync(SEED_POLL_INTERVAL_MS))
  expect(fetch).toHaveBeenCalledTimes(2)
  expect(fetch.mock.calls[1][0]).toBe(`${path}/job-1?org_id=org-1`)
  expect(fetch.mock.calls[1][1].method).toBe('GET')
  expect(map.result.current).toBe('done')
  expect(JSON.stringify(window.localStorage)).not.toContain(url)
  await act(() => vi.advanceTimersByTimeAsync(60 * 60_000))
  expect(map.result.current).toBe('idle')
})

test('completion in another tab releases a pending poll and the old response cannot overwrite it', async () => {
  vi.useFakeTimers()
  let rejectPoll
  const fetch = vi.fn()
    .mockResolvedValueOnce(response({ job_id: 'job-2' }, 202))
    .mockImplementationOnce(() => new Promise((_, reject) => { rejectPoll = reject }))
  vi.stubGlobal('fetch', fetch)
  await startOnboardingWebsite({ orgId, url })
  const map = renderHook(() => useOnboardingWebsite(orgId))
  await act(() => vi.advanceTimersByTimeAsync(SEED_POLL_INTERVAL_MS))
  const signal = fetch.mock.calls[1][1].signal
  expect(signal.aborted).toBe(false)
  const key = window.localStorage.key(0)
  await act(async () => {
    window.localStorage.setItem(key, JSON.stringify({ status: 'done', expiresAt: Date.now() + 1000 }))
    window.dispatchEvent(new StorageEvent('storage', { key }))
  })
  expect(signal.aborted).toBe(true)
  await act(async () => rejectPoll(new Error('cancelled')))
  expect(map.result.current).toBe('done')
})

test('failed import is nonblocking with storage disabled and polling stops at its deadline', async () => {
  vi.useFakeTimers()
  vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new Error('blocked') })
  const fetch = vi.fn()
    .mockResolvedValueOnce(response({ code: 'blocked_url' }, 422))
    .mockResolvedValueOnce(response({ job_id: 'job-3' }, 202))
    .mockImplementationOnce(() => new Promise(() => {}))
  vi.stubGlobal('fetch', fetch)
  const org = 'no-storage'
  const map = renderHook(() => useOnboardingWebsite(org))
  await act(() => startOnboardingWebsite({ orgId: org, url }))
  expect(map.result.current).toBe('error')
  await act(() => startOnboardingWebsite({ orgId: org, url }))
  expect(map.result.current).toBe('loading')
  await act(() => vi.advanceTimersByTimeAsync(5 * 60_000))
  expect(map.result.current).toBe('error')
  expect(fetch.mock.calls[2][1].signal.aborted).toBe(true)
})
