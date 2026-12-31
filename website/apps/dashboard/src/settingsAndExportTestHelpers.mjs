// settingsAndExportTestHelpers.mjs — shared full-App fetch fixture for the
// Stage 5 (#17585) Settings, Export, Permissions, and Modal Containment DOM
// test suites. Kept as `.mjs` so Vitest files import it cleanly without
// matching `node --test src/*.test.js` or static `*.jsx?` source scans.
import { vi } from 'vitest'

export function makeFullAppFetch({
  delayOnboarding = false,
  role = 'owner',
  tier = 'team',
  members = null,
  pointCount = null,
  onboardingState = null,
  onboardingComplete = true,
  graphsError = false,
  exportReauth = false,
  identityHandler = null,
  hostedConnectorsHandler = null,
  permissionsConfig = null,
  permConfigHandler = null,
  meAgentsHandler = null,
  onPublicEndpointPost = null,
} = {}) {
  let resolveOnboarding = null
  const onboardingGate = delayOnboarding
    ? new Promise((r) => { resolveOnboarding = r })
    : Promise.resolve()

  const jsonRes = (data, status = 200) => ({
    ok: status >= 200 && status < 300,
    status,
    headers: { get: (k) => (String(k).toLowerCase() === 'content-type' ? 'application/json' : null) },
    json: async () => data,
    text: async () => JSON.stringify(data),
  })

  const fetchMock = vi.fn(async (rawUrl, init = {}) => {
    const url = String(rawUrl)
    if (url.includes('/api/session')) {
      return jsonRes({
        user: { id: 'u-1', email: 'owner@acme.co', displayName: 'Owner' },
        expiresAt: '2099-01-01T00:00:00Z',
      })
    }
    if (url.includes('/export') && exportReauth) {
      return jsonRes({ detail: { error_code: 'REAUTH_REQUIRED', message: 'Recent sign-in required.' } }, 403)
    }
    if (url.includes('/v1/me/agents') && typeof meAgentsHandler === 'function') {
      const out = await meAgentsHandler(url, init)
      if (out) return jsonRes(out.data, out.status ?? 200)
    }
    if (url.includes('/v1/permissions/') && typeof permConfigHandler === 'function') {
      const out = await permConfigHandler(url, init)
      if (out) return jsonRes(out.data, out.status ?? 200)
    }
    if (url.includes('/v1/permissions/public-endpoints') && init?.method === 'POST') {
      const payload = JSON.parse(init.body || '{}')
      onPublicEndpointPost?.(payload)
      return jsonRes({
        public_slug: payload.public_slug || 'pub',
        key_id: 'pk_pub_1',
        api_key: 'pub-demo-key',
      })
    }
    if (url.includes('/v1/permissions/config') && permissionsConfig) {
      const cfg = typeof permissionsConfig === 'function' ? permissionsConfig(url) : permissionsConfig
      return jsonRes(cfg)
    }
    if (url.includes('/v1/permissions/agents')) {
      return jsonRes({ agents: [] })
    }
    if (url.includes('/v1/permissions/groups')) {
      return jsonRes({ groups: [] })
    }
    if (url.includes('/v1/permissions/space-grants')) {
      return jsonRes({ grants: [] })
    }
    if (url.includes('/v1/user/identity') || url.includes('/identities')) {
      if (typeof identityHandler === 'function') {
        const out = await identityHandler(url, init)
        return jsonRes(out.data, out.status ?? 200)
      }
      return jsonRes({ email: 'owner@acme.co', methods: [{ provider: 'email' }] })
    }
    if (url.includes('/v1/connectors/') && typeof hostedConnectorsHandler === 'function') {
      const out = await hostedConnectorsHandler(url, init)
      if (out) return jsonRes(out.data, out.status ?? 200)
    }
    if (url.includes('/v1/team/keys')) {
      return jsonRes([])
    }
    if (url.includes('/v1/team/alerts')) {
      return jsonRes({ alerts: [] })
    }
    if (url.includes('/v1/team')) {
      return jsonRes({
        id: 'org-r8',
        org_id: 'org-r8',
        org_name: 'Acme',
        name: 'Acme',
        tier,
        role,
        ...(pointCount != null ? { point_count: pointCount, graph_ready: true } : {}),
        points_count: pointCount != null ? pointCount : 10,
        max_points: 1000,
        onboarding_completed: onboardingComplete,
      })
    }
    if (url.includes('/v1/organizations')) {
      if (url.includes('/members')) {
        return jsonRes(members || [
          { user_id: '11111111-1111-1111-1111-111111111111', email: 'owner@acme.co', role, status: 'active' },
        ])
      }
      if (url.includes('/usage')) return jsonRes({ points: 10, limit: 1000 })
      return jsonRes([
        {
          id: 'org-r8',
          org_id: 'org-r8',
          org_name: 'Acme',
          name: 'Acme',
          tier,
          role,
          ...(pointCount != null ? { point_count: pointCount, graph_ready: true } : {}),
          points_count: pointCount != null ? pointCount : 10,
          onboarding_completed: onboardingComplete,
        },
      ])
    }
    if (url.includes('/v1/graphs')) {
      if (graphsError) {
        return jsonRes({ detail: 'Control plane temporarily unavailable' }, 503)
      }
      return jsonRes([
        { graph_id: 'default', name: 'Default', kind: 'default', is_default: true, status: 'active' },
        { graph_id: 'g_bbbbbbbbbbbbbbbb', name: 'Research', kind: 'custom', is_default: false, status: 'active' },
      ])
    }
    if (url.includes('/v1/onboarding/state')) {
      await onboardingGate
      return jsonRes({
        onboarding: onboardingState || {
          github_connected: false,
          issues_enabled: false,
          session_recording: true,
          capture_extract: true,
          auto_inject: true,
        },
        onboarding_complete: onboardingComplete,
      })
    }
    if (url.includes('/v1/sessions')) {
      return jsonRes({ sessions: [] })
    }
    if (url.includes('/sense-making/goals')) {
      return jsonRes({ goals: [], capabilities: { can_write: true } })
    }
    if (url.includes('/sense-making/decisions')) {
      return jsonRes({ decisions: [], logged_notes_count: 0, capabilities: { can_write: true } })
    }
    if (url.includes('/sense-making/indicators/feeds')) {
      return jsonRes({ connected: [], catalog: [] })
    }
    if (url.includes('/v1/connectors')) {
      return jsonRes({ connectors: [], items: [] })
    }
    if (url.includes('/v1/keys') || url.includes('/v1/agents') || url.includes('/v1/alerts') || url.includes('/v1/demand')) {
      return jsonRes({ keys: [], agents: [], alerts: [], items: [] })
    }
    return jsonRes({})
  })

  return { fetchMock, resolveOnboarding: () => resolveOnboarding?.() }
}
