// #17566/#17590 D8: server status lifecycle for the selected org's attribution
// question. Status is cached for the current setup visit only; leaving setup or
// switching orgs discards nonterminal state and invalidates in-flight reads so
// re-entry reconciles against the server instead of blocking forever or
// re-prompting after an off-screen save.
import { useEffect, useRef, useState } from 'react'

export function isTerminalAttributionStatus(status) {
  return status === 'answered' || status === 'skipped'
}

export function useWizardAttributionStatus({
  inSetup = false,
  hasOrg = false,
  activeOrgId = '',
  step = 0,
  completed = false,
  oauthReturn = false,
  apiImpl = null,
} = {}) {
  const [entry, setEntry] = useState({ orgId: '', status: '' })
  const entryRef = useRef(entry)
  const seqRef = useRef(0)
  const orgRef = useRef(activeOrgId)
  const apiRef = useRef(apiImpl)
  orgRef.current = activeOrgId
  apiRef.current = apiImpl

  const applyEntry = (next) => {
    entryRef.current = next
    setEntry(next)
  }

  // Cleanup runs on leaving setup, changing activeOrgId, and unmount: any
  // outstanding GET is obsolete, and a nonterminal cached status (loading,
  // pending, unavailable) must not survive to suppress the next visit's GET.
  useEffect(() => {
    return () => {
      seqRef.current += 1
      const current = entryRef.current
      if (isTerminalAttributionStatus(current.status)) return
      if (current.orgId !== '' || current.status !== '') {
        applyEntry({ orgId: '', status: '' })
      }
    }
  }, [inSetup, activeOrgId])

  useEffect(() => {
    if (!inSetup) return
    if (!hasOrg || !activeOrgId) return
    if (completed || oauthReturn) return
    if (step !== 0 && step !== 1) return
    const current = entryRef.current
    if (current.orgId === activeOrgId && current.status !== '') return
    const seq = ++seqRef.current
    applyEntry({ orgId: activeOrgId, status: 'loading' })
    const doApi = apiRef.current
    if (typeof doApi !== 'function') {
      applyEntry({ orgId: activeOrgId, status: 'unavailable' })
      return
    }
    Promise.resolve(doApi(
      `/v1/onboarding/attribution?org_id=${encodeURIComponent(activeOrgId)}`,
      { useSession: true },
    ))
      .then((res) => {
        if (seqRef.current !== seq) return
        if (orgRef.current !== activeOrgId) return
        const next = res && (res.status === 'pending' || res.status === 'answered' || res.status === 'skipped')
          ? res.status
          : 'unavailable'
        applyEntry({ orgId: activeOrgId, status: next })
      })
      .catch(() => {
        if (seqRef.current !== seq) return
        if (orgRef.current !== activeOrgId) return
        applyEntry({ orgId: activeOrgId, status: 'unavailable' })
      })
  }, [inSetup, hasOrg, activeOrgId, step, completed, oauthReturn, entry])

  const markTerminal = (orgId, status) => {
    if (!orgId) return
    applyEntry({ orgId, status: status === 'skipped' ? 'skipped' : 'answered' })
  }

  return {
    orgId: entry.orgId,
    status: entry.status,
    markTerminal,
  }
}
