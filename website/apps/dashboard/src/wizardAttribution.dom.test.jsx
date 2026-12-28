// #17566 D8: executed DOM tests for the post-signup attribution screen.
import React from 'react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'
import { WizardAttribution } from './WizardAttribution.jsx'
import { useWizardAttributionStatus } from './wizardAttributionStatus.js'
import { WIZARD_ATTRIBUTION_OPTIONS, attributionEligible, attributionAwaitingStatus } from './wizardFlow.js'

const here = dirname(fileURLToPath(import.meta.url))

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

function jsonResponse(body, status = 200) {
  return { ok: status >= 200 && status < 300, status, json: async () => body }
}

function makeFetch({ submit = null, shown = null } = {}) {
  const calls = []
  const fetchImpl = vi.fn((url, init) => {
    const body = init && typeof init.body === 'string' ? JSON.parse(init.body) : null
    const entry = { url: String(url), init, body }
    calls.push(entry)
    if (String(url).includes('/attribution/shown')) {
      return Promise.resolve(shown ? shown(entry, calls) : jsonResponse({ created: true }))
    }
    if (submit) return submit(entry, calls)
    return Promise.resolve(jsonResponse({ status: 'answered', created: true }))
  })
  return { fetchImpl, calls, attributionCalls: () => calls.filter((c) => c.url.includes('/attribution?')) }
}


function AttributionStatusHarness({
  inSetup = true,
  orgId = 'org-b',
  step = 1,
  hasOrg = true,
  completed = false,
  oauthReturn = false,
  apiImpl = null,
  fetchImpl = null,
  onDone = null,
}) {
  const { orgId: statusOrgId, status, markTerminal } = useWizardAttributionStatus({
    inSetup,
    hasOrg,
    activeOrgId: orgId,
    step,
    completed,
    oauthReturn,
    apiImpl,
  })
  const statusForOrg = statusOrgId && statusOrgId === orgId ? status : ''
  const gate = { hasOrg, orgId, statusOrgId, status: statusForOrg, step, completed, oauthReturn }
  const active = attributionEligible(gate)
  const waiting = attributionAwaitingStatus(gate)
  return (
    <div>
      <div data-testid="status">{statusForOrg}</div>
      <div data-testid="active">{String(active)}</div>
      <div data-testid="waiting">{String(waiting)}</div>
      {inSetup && active && (
        <WizardAttribution
          key={statusOrgId || orgId}
          orgId={orgId}
          fetchImpl={fetchImpl}
          onDone={(terminal, submittedOrgId) => {
            if (!submittedOrgId || submittedOrgId !== orgId) return
            markTerminal(submittedOrgId, terminal)
            if (onDone) onDone(terminal, submittedOrgId)
          }}
        />
      )}
      {inSetup && waiting && <div data-testid="fork-hold" />}
      {inSetup && !active && !waiting && <div data-testid="fork" />}
    </div>
  )
}

describe('WizardAttribution', () => {
  test('renders the §3 question/helper and all 13 options in order in an accessible fieldset', async () => {
    const { fetchImpl } = makeFetch()
    render(<WizardAttribution orgId="org-1" orgName="Acme" fetchImpl={fetchImpl} />)

    const heading = screen.getByRole('heading', { level: 1, name: 'How did you first hear about us?' })
    expect(document.activeElement).toBe(heading)
    expect(screen.getByText(
      'This helps us understand where people find Tortoise. One tap — you can skip.',
    )).toBeTruthy()
    expect(screen.getByText('Acme')).toBeTruthy()

    // fieldset/legend gives the radio group its accessible name
    const group = screen.getByRole('group', { name: 'How did you first hear about us?' })
    expect(group.tagName).toBe('FIELDSET')
    const radios = screen.getAllByRole('radio')
    expect(radios).toHaveLength(13)
    expect(radios.map((r) => r.getAttribute('value'))).toEqual(
      WIZARD_ATTRIBUTION_OPTIONS.map((o) => o.id),
    )
    // every option has a screen-reader accessible name equal to the exact label
    for (const opt of WIZARD_ATTRIBUTION_OPTIONS) {
      expect(screen.getByRole('radio', { name: opt.label })).toBeTruthy()
    }
    // the long Community label is rendered in full (responsive wrapping is CSS)
    expect(screen.getByText(
      'Community (Discord, Slack, forum, Reddit, Hacker News, Product Hunt)',
    )).toBeTruthy()

    // shown receipt posts after visible mount, once, carrying the org + version
    await waitFor(() => expect(fetchImpl.mock.calls.length).toBe(1))
    const [shownUrl, shownInit] = fetchImpl.mock.calls[0]
    expect(shownUrl).toBe('/api/v1/onboarding/attribution/shown?org_id=org-1')
    expect(shownInit.method).toBe('POST')
    expect(JSON.parse(shownInit.body)).toEqual({
      org_id: 'org-1',
      question_version: 'd8_v1',
    })
  })

  test('one tap selects, Continue commits (no auto-submit on radio change), double click sends one request', async () => {
    let resolveSubmit
    const pending = new Promise((resolve) => { resolveSubmit = resolve })
    let submitCount = 0
    const { fetchImpl, attributionCalls } = makeFetch({
      submit: () => {
        submitCount += 1
        return pending
      },
    })
    const onDone = vi.fn()
    render(<WizardAttribution orgId="org-1" fetchImpl={fetchImpl} onDone={onDone} />)

    // Continue requires a selection; Skip is available without one
    const continueBtn = screen.getByRole('button', { name: 'Continue' })
    expect(continueBtn.disabled).toBe(true)
    expect(screen.getByRole('button', { name: 'Skip for now' }).disabled).toBe(false)

    fireEvent.click(screen.getByRole('radio', { name: 'X / Twitter' }))
    expect(screen.getByRole('radio', { name: 'X / Twitter' }).checked).toBe(true)
    // selecting a radio never auto-submits
    await new Promise((r) => setTimeout(r, 0))
    expect(attributionCalls()).toHaveLength(0)
    expect(onDone).not.toHaveBeenCalled()
    expect(continueBtn.disabled).toBe(false)

    // double click while busy sends exactly one request; controls disabled
    fireEvent.click(continueBtn)
    fireEvent.click(continueBtn)
    expect(submitCount).toBe(1)
    expect(continueBtn.disabled).toBe(true)
    expect(screen.getByRole('button', { name: 'Skip for now' }).disabled).toBe(true)
    const call = attributionCalls()[0]
    expect(call.url).toBe('/api/v1/onboarding/attribution?org_id=org-1')
    expect(call.init.method).toBe('POST')
    expect(call.body).toEqual({
      org_id: 'org-1',
      question_version: 'd8_v1',
      attribution_source: 'x',
    })

    resolveSubmit(jsonResponse({ status: 'answered', created: true }))
    await waitFor(() => expect(onDone).toHaveBeenCalledTimes(1))
    expect(onDone).toHaveBeenCalledWith('answered', 'org-1')
  })

  test('Other reveals an optional 200-char single-line input and clears it when switching away', async () => {
    const { fetchImpl, attributionCalls } = makeFetch()
    const onDone = vi.fn()
    render(<WizardAttribution orgId="org-1" fetchImpl={fetchImpl} onDone={onDone} />)

    fireEvent.click(screen.getByRole('radio', { name: 'Other' }))
    const input = screen.getByLabelText('Where? (optional — no personal information, please)')
    expect(input.tagName).toBe('INPUT')
    expect(input.getAttribute('type')).toBe('text')
    expect(input.getAttribute('maxlength')).toBe('200')
    fireEvent.change(input, { target: { value: 'x'.repeat(250) } })
    expect(input.value.length).toBe(200)

    // switch away -> input unmounts and the text is cleared
    fireEvent.click(screen.getByRole('radio', { name: 'LinkedIn' }))
    expect(screen.queryByLabelText('Where? (optional — no personal information, please)')).toBeNull()
    fireEvent.click(screen.getByRole('radio', { name: 'Other' }))
    expect(screen.getByLabelText('Where? (optional — no personal information, please)').value).toBe('')

    // submitting with Other text sends attribution_free_text
    fireEvent.change(
      screen.getByLabelText('Where? (optional — no personal information, please)'),
      { target: { value: '  a friend told me  ' } },
    )
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }))
    await waitFor(() => expect(onDone).toHaveBeenCalledTimes(1))
    const call = attributionCalls()[0]
    expect(call.body).toEqual({
      org_id: 'org-1',
      question_version: 'd8_v1',
      attribution_source: 'other',
      attribution_free_text: 'a friend told me',
    })

    cleanup()
    // Optional: empty Other text sends no free-text field
    const second = makeFetch()
    const secondDone = vi.fn()
    render(<WizardAttribution orgId="org-2" fetchImpl={second.fetchImpl} onDone={secondDone} />)
    fireEvent.click(screen.getByRole('radio', { name: 'Other' }))
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }))
    await waitFor(() => expect(secondDone).toHaveBeenCalledTimes(1))
    expect(second.attributionCalls()[0].body).toEqual({
      org_id: 'org-2',
      question_version: 'd8_v1',
      attribution_source: 'other',
    })
  })

  test('Prefer not to say is an answer distinct from Skip; Skip works without a selection', async () => {
    const answerEnv = makeFetch()
    const onAnswer = vi.fn()
    render(<WizardAttribution orgId="org-1" fetchImpl={answerEnv.fetchImpl} onDone={onAnswer} />)
    fireEvent.click(screen.getByRole('radio', { name: 'Prefer not to say' }))
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }))
    await waitFor(() => expect(onAnswer).toHaveBeenCalledTimes(1))
    expect(answerEnv.attributionCalls()[0].body).toEqual({
      org_id: 'org-1',
      question_version: 'd8_v1',
      attribution_source: 'prefer_not_to_say',
    })
    expect(onAnswer).toHaveBeenCalledWith('answered', 'org-1')

    cleanup()
    const skipEnv = makeFetch({ submit: () => Promise.resolve(jsonResponse({ status: 'skipped', created: true })) })
    const onSkip = vi.fn()
    render(<WizardAttribution orgId="org-1" fetchImpl={skipEnv.fetchImpl} onDone={onSkip} />)
    // no selection; Skip still enabled and commits a skip payload (no source)
    expect(screen.getByRole('button', { name: 'Continue' }).disabled).toBe(true)
    fireEvent.click(screen.getByRole('button', { name: 'Skip for now' }))
    await waitFor(() => expect(onSkip).toHaveBeenCalledTimes(1))
    expect(skipEnv.attributionCalls()[0].body).toEqual({
      org_id: 'org-1',
      question_version: 'd8_v1',
      skipped: true,
    })
    expect(onSkip).toHaveBeenCalledWith('skipped', 'org-1')
  })

  test('a failed submit keeps the selection, announces the failure, and retries cleanly', async () => {
    let attempt = 0
    const { fetchImpl, attributionCalls } = makeFetch({
      submit: () => {
        attempt += 1
        if (attempt === 1) return Promise.resolve(jsonResponse({ detail: 'storage down' }, 503))
        return Promise.resolve(jsonResponse({ status: 'answered', created: true }, 200))
      },
    })
    const onDone = vi.fn()
    render(<WizardAttribution orgId="org-1" fetchImpl={fetchImpl} onDone={onDone} />)
    fireEvent.click(screen.getByRole('radio', { name: 'GitHub' }))
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }))
    const alert = await screen.findByRole('alert')
    expect(alert.textContent).toMatch(/Could not save your answer right now — try again\./)
    expect(onDone).not.toHaveBeenCalled()
    // selection retained and controls enabled for retry + skip
    expect(screen.getByRole('radio', { name: 'GitHub' }).checked).toBe(true)
    expect(screen.getByRole('button', { name: 'Continue' }).disabled).toBe(false)
    expect(screen.getByRole('button', { name: 'Skip for now' }).disabled).toBe(false)

    fireEvent.click(screen.getByRole('button', { name: 'Continue' }))
    await waitFor(() => expect(onDone).toHaveBeenCalledTimes(1))
    expect(attributionCalls()).toHaveLength(2)
    expect(attributionCalls()[1].body.attribution_source).toBe('github')
  })

  test('a 422 is surfaced as a validation failure and never acknowledges the choice as saved', async () => {
    const { fetchImpl } = makeFetch({
      submit: () => Promise.resolve(jsonResponse({ detail: 'invalid' }, 422)),
    })
    const onDone = vi.fn()
    render(<WizardAttribution orgId="org-1" fetchImpl={fetchImpl} onDone={onDone} />)
    fireEvent.click(screen.getByRole('radio', { name: 'LinkedIn' }))
    fireEvent.click(screen.getByRole('button', { name: 'Continue' }))
    const alert = await screen.findByRole('alert')
    expect(alert.textContent).toMatch(/could not be saved/i)
    expect(onDone).not.toHaveBeenCalled()
  })

  test('a late submit from org A never acknowledges org B after unmount/remount or an org switch', async () => {
    let resolveA
    const pendingA = new Promise((resolve) => { resolveA = resolve })
    const envA = makeFetch({ submit: () => pendingA })
    const doneA = vi.fn()
    const first = render(<WizardAttribution orgId="org-a" fetchImpl={envA.fetchImpl} onDone={doneA} />)
    fireEvent.click(screen.getByRole('button', { name: 'Skip for now' }))
    expect(envA.attributionCalls()).toHaveLength(1)
    first.unmount()

    const envB = makeFetch()
    const doneB = vi.fn()
    render(<WizardAttribution orgId="org-b" fetchImpl={envB.fetchImpl} onDone={doneB} />)
    await waitFor(() => expect(envB.calls.filter((c) => c.url.includes('/attribution/shown'))).toHaveLength(1))
    resolveA(jsonResponse({ status: 'skipped', created: true }))
    await new Promise((r) => setTimeout(r, 0))
    expect(doneA).not.toHaveBeenCalled()
    expect(doneB).not.toHaveBeenCalled()
    expect(screen.getByRole('button', { name: 'Skip for now' }).disabled).toBe(false)
    expect(screen.getByRole('button', { name: 'Continue' }).disabled).toBe(true)
    cleanup()

    let resolveC
    const pendingC = new Promise((resolve) => { resolveC = resolve })
    const envC = makeFetch({ submit: () => pendingC })
    const doneC = vi.fn()
    const { rerender } = render(<WizardAttribution orgId="org-c" fetchImpl={envC.fetchImpl} onDone={doneC} />)
    fireEvent.click(screen.getByRole('button', { name: 'Skip for now' }))
    rerender(<WizardAttribution orgId="org-d" fetchImpl={envC.fetchImpl} onDone={doneC} />)
    resolveC(jsonResponse({ status: 'skipped', created: true }))
    await new Promise((r) => setTimeout(r, 0))
    expect(doneC).not.toHaveBeenCalled()
    expect(screen.getByRole('button', { name: 'Skip for now' }).disabled).toBe(false)
  })

  test('org switch discards the previous org selection/free text and records shown for the new org', async () => {
    const { fetchImpl, calls } = makeFetch()
    const { rerender } = render(<WizardAttribution orgId="org-1" fetchImpl={fetchImpl} />)
    fireEvent.click(screen.getByRole('radio', { name: 'Other' }))
    fireEvent.change(
      screen.getByLabelText('Where? (optional — no personal information, please)'),
      { target: { value: 'old org text' } },
    )
    await waitFor(() => expect(calls.filter((c) => c.url.includes('/attribution/shown'))).toHaveLength(1))

    rerender(<WizardAttribution orgId="org-2" fetchImpl={fetchImpl} />)
    await waitFor(() => {
      expect(calls.filter((c) => c.url.includes('/attribution/shown'))).toHaveLength(2)
    })
    expect(calls.filter((c) => c.url.includes('/attribution/shown'))[1].url)
      .toBe('/api/v1/onboarding/attribution/shown?org_id=org-2')
    // selection reset: no radio checked, no Other input
    expect(screen.getAllByRole('radio').every((r) => !r.checked)).toBe(true)
    expect(screen.queryByLabelText('Where? (optional — no personal information, please)')).toBeNull()
  })

  test('keyboard contract: native same-name radios, submit button, and no submit on radio keydown', () => {
    const { fetchImpl, attributionCalls } = makeFetch()
    render(<WizardAttribution orgId="org-1" fetchImpl={fetchImpl} />)
    const radios = screen.getAllByRole('radio')
    expect(new Set(radios.map((r) => r.getAttribute('name'))).size).toBe(1)
    expect(radios.every((r) => r.tagName === 'INPUT')).toBe(true)
    const first = radios[0]
    first.focus()
    expect(document.activeElement).toBe(first)
    fireEvent.keyDown(first, { key: 'ArrowDown' })
    fireEvent.keyDown(first, { key: ' ' })
    expect(attributionCalls()).toHaveLength(0)
    expect(screen.getByRole('button', { name: 'Continue' }).getAttribute('type')).toBe('submit')
    expect(screen.getByRole('button', { name: 'Skip for now' }).getAttribute('type')).toBe('button')
  })

  test('narrow mobile: responsive CSS stacks the options and lets long labels wrap', () => {
    const css = readFileSync(join(here, 'index.css'), 'utf8')
    expect(css).toMatch(/\.attribution-options\s*\{[^}]*grid-template-columns:\s*repeat\(2/)
    expect(css).toMatch(/@media \(max-width: 560px\)\s*\{[\s\S]*?\.attribution-options\s*\{[^}]*grid-template-columns:\s*1fr/)
    expect(css).toMatch(/\.attribution-option\s*\{[^}]*overflow-wrap:\s*anywhere/)
    expect(css).toMatch(/\.attribution-option\s*\{[^}]*min-height:\s*44px/)
  })

  test('main.jsx places the D8 card at the pre-fork point, holds while status loads, and keys by org', () => {
    const src = readFileSync(join(here, 'main.jsx'), 'utf8')
    const activeIdx = src.indexOf(') : wizardAttributionActive ? (')
    const waitingIdx = src.indexOf(') : wizardAttributionWaiting ? (')
    const headIdx = src.indexOf('<div className="welcome-head">')
    const provisionErrIdx = src.indexOf(') : welcomeProvisionError ? (')
    expect(activeIdx).toBeGreaterThan(-1)
    expect(provisionErrIdx).toBeGreaterThan(-1)
    expect(activeIdx).toBeGreaterThan(provisionErrIdx)
    // active and waiting both sit before the normal welcome-head/wizard render
    expect(activeIdx).toBeLessThan(headIdx)
    expect(waitingIdx).toBeLessThan(headIdx)
    expect(src).toMatch(/<WizardAttribution[\s\S]{0,200}key=\{wizardAttributionOrgId\}/)
    // the status hook is org-pinned, discards stale responses, and clears
    // nonterminal status on setup exit / org switch (#17590)
    const statusSrc = readFileSync(join(here, 'wizardAttributionStatus.js'), 'utf8')
    expect(src).toContain("import { useWizardAttributionStatus } from './wizardAttributionStatus.js'")
    expect(src).toMatch(/useWizardAttributionStatus\(\{/)
    expect(statusSrc).toContain('/v1/onboarding/attribution?org_id=')
    expect(statusSrc).toContain('if (orgRef.current !== activeOrgId) return')
    expect(statusSrc).toContain('isTerminalAttributionStatus(current.status)')
    // completion comes from the selected org's live projection, never the
    // session-latched onboardingComplete flag
    expect(src).toMatch(/const wizardAttributionCompleted = attributionOrgCompleted\(\{/)
    expect(src).toContain('setOnboardingOrgId(_teamAtCall)')
    expect(src).toContain('if (!submittedOrgId || submittedOrgId !== orgIdRef.current) return')
  })

  test('#17590: abandoned status GET across setup exit and org switch re-fetches on re-entry', async () => {
    const requests = []
    const resolvers = []
    const apiImpl = vi.fn((url) => {
      requests.push(url)
      return new Promise((resolve) => { resolvers.push(resolve) })
    })
    const env = makeFetch()
    const { rerender } = render(
      <AttributionStatusHarness inSetup orgId="org-b" apiImpl={apiImpl} fetchImpl={env.fetchImpl} />,
    )
    await waitFor(() => expect(requests).toHaveLength(1))
    expect(requests[0]).toBe('/v1/onboarding/attribution?org_id=org-b')
    expect(screen.getByTestId('waiting').textContent).toBe('true')

    // leave setup, switch to org A outside setup, then let B's old GET resolve
    rerender(<AttributionStatusHarness inSetup={false} orgId="org-b" apiImpl={apiImpl} fetchImpl={env.fetchImpl} />)
    rerender(<AttributionStatusHarness inSetup={false} orgId="org-a" apiImpl={apiImpl} fetchImpl={env.fetchImpl} />)
    expect(requests).toHaveLength(1)
    resolvers[0]({ status: 'pending' })
    await new Promise((r) => setTimeout(r, 0))
    expect(screen.getByTestId('status').textContent).toBe('')

    // return to B and reopen setup at step 1: fresh GET fires and holds the fork
    rerender(<AttributionStatusHarness inSetup orgId="org-b" apiImpl={apiImpl} fetchImpl={env.fetchImpl} />)
    await waitFor(() => expect(requests).toHaveLength(2))
    expect(requests[1]).toBe('/v1/onboarding/attribution?org_id=org-b')
    expect(screen.getByTestId('waiting').textContent).toBe('true')
    expect(screen.getByTestId('active').textContent).toBe('false')

    resolvers[1]({ status: 'pending' })
    await waitFor(() => expect(screen.getByTestId('active').textContent).toBe('true'))
    expect(screen.getByTestId('waiting').textContent).toBe('false')
    expect(screen.getByRole('heading', { name: 'How did you first hear about us?' })).toBeTruthy()
  })

  test('#17590: successful off-screen save reconciles terminal status on re-entry with no re-prompt', async () => {
    const requests = []
    const resolvers = []
    const apiImpl = vi.fn((url) => {
      requests.push(url)
      return new Promise((resolve) => { resolvers.push(resolve) })
    })
    let resolvePost
    const postPromise = new Promise((resolve) => { resolvePost = resolve })
    const env = makeFetch({ submit: () => postPromise })
    const { rerender } = render(
      <AttributionStatusHarness inSetup orgId="org-b" apiImpl={apiImpl} fetchImpl={env.fetchImpl} />,
    )
    await waitFor(() => expect(requests).toHaveLength(1))
    resolvers[0]({ status: 'pending' })
    await waitFor(() => expect(screen.getByTestId('active').textContent).toBe('true'))
    expect(screen.getByRole('heading', { name: 'How did you first hear about us?' })).toBeTruthy()

    // Skip leaves a POST pending; setup exits while it is in flight
    fireEvent.click(screen.getByRole('button', { name: 'Skip for now' }))
    expect(env.attributionCalls()).toHaveLength(1)
    rerender(<AttributionStatusHarness inSetup={false} orgId="org-b" apiImpl={apiImpl} fetchImpl={env.fetchImpl} />)
    resolvePost(jsonResponse({ status: 'skipped', created: true }))
    await new Promise((r) => setTimeout(r, 0))
    expect(env.attributionCalls()).toHaveLength(1)
    expect(requests).toHaveLength(1)

    // reopen the same org at step 1 without reloading: reconcile via fresh GET
    rerender(<AttributionStatusHarness inSetup orgId="org-b" apiImpl={apiImpl} fetchImpl={env.fetchImpl} />)
    await waitFor(() => expect(requests).toHaveLength(2))
    expect(requests[1]).toBe('/v1/onboarding/attribution?org_id=org-b')
    expect(screen.getByTestId('waiting').textContent).toBe('true')
    expect(screen.queryByRole('heading', { name: 'How did you first hear about us?' })).toBeNull()

    resolvers[1]({ status: 'skipped' })
    await waitFor(() => expect(screen.getByTestId('fork')).toBeTruthy())
    expect(screen.getByTestId('active').textContent).toBe('false')
    expect(screen.getByTestId('waiting').textContent).toBe('false')
    expect(screen.queryByRole('heading', { name: 'How did you first hear about us?' })).toBeNull()
  })

  test('#17590: failed off-screen save reconciles pending status and permits retry', async () => {
    const requests = []
    const resolvers = []
    const apiImpl = vi.fn((url) => {
      requests.push(url)
      return new Promise((resolve) => { resolvers.push(resolve) })
    })
    let submitCount = 0
    let resolveFirstPost
    let resolveSecondPost
    const firstPost = new Promise((resolve) => { resolveFirstPost = resolve })
    const secondPost = new Promise((resolve) => { resolveSecondPost = resolve })
    const env = makeFetch({
      submit: () => {
        submitCount += 1
        return submitCount === 1 ? firstPost : secondPost
      },
    })
    const { rerender } = render(
      <AttributionStatusHarness inSetup orgId="org-b" apiImpl={apiImpl} fetchImpl={env.fetchImpl} />,
    )
    await waitFor(() => expect(requests).toHaveLength(1))
    resolvers[0]({ status: 'pending' })
    await waitFor(() => expect(screen.getByTestId('active').textContent).toBe('true'))

    fireEvent.click(screen.getByRole('button', { name: 'Skip for now' }))
    await waitFor(() => expect(env.attributionCalls()).toHaveLength(1))
    rerender(<AttributionStatusHarness inSetup={false} orgId="org-b" apiImpl={apiImpl} fetchImpl={env.fetchImpl} />)
    resolveFirstPost(jsonResponse({ detail: 'storage down' }, 503))
    await new Promise((r) => setTimeout(r, 0))
    expect(requests).toHaveLength(1)

    // re-entry fetches pending again and renders the prompt for a clean retry
    rerender(<AttributionStatusHarness inSetup orgId="org-b" apiImpl={apiImpl} fetchImpl={env.fetchImpl} />)
    await waitFor(() => expect(requests).toHaveLength(2))
    resolvers[1]({ status: 'pending' })
    await waitFor(() => expect(screen.getByTestId('active').textContent).toBe('true'))
    expect(screen.getByTestId('waiting').textContent).toBe('false')
    expect(screen.getByRole('button', { name: 'Skip for now' }).disabled).toBe(false)

    fireEvent.click(screen.getByRole('button', { name: 'Skip for now' }))
    expect(env.attributionCalls()).toHaveLength(2)
    resolveSecondPost(jsonResponse({ status: 'skipped', created: true }))
    await waitFor(() => expect(screen.getByTestId('fork')).toBeTruthy())
    expect(screen.getByTestId('active').textContent).toBe('false')
    expect(screen.queryByRole('heading', { name: 'How did you first hear about us?' })).toBeNull()
  })

})
