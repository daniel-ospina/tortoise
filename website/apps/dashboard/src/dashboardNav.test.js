// dashboardNav.test.js — Stage 5 (#17585 / D18 / D19 Option A) unit tests.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  ACCESS_SUBTABS_ADVANCED,
  ACCESS_SUBTABS_ADVANCED_MEMBER,
  ACCESS_SUBTABS_BUILDER,
  ACCESS_SUBTABS_STANDARD,
  KNOWLEDGE_CAPTURED_SESSIONS_SECTION_ID,
  KNOWLEDGE_SOURCES_HASH,
  KNOWLEDGE_SOURCES_SECTION_ID,
  PROFILE_AGENTS_SECTION_ID,
  SETTINGS_SECTIONS,
  TOP_NAV_TABS,
  accessSubTabsForTier,
  buildDashboardHash,
  isAdvancedPermissionsTier,
  normalizeNavTarget,
  resolveDashboardHash,
} from './dashboardNav.js'

test('#17585: top navigation has exactly 4 canonical tabs (Overview, Knowledge, Graphs & Access, Settings)', () => {
  assert.equal(TOP_NAV_TABS.length, 4)
  assert.deepEqual(
    TOP_NAV_TABS.map((t) => t.label),
    ['Overview', 'Knowledge', 'Graphs & Access', 'Settings'],
  )
  assert.deepEqual(
    TOP_NAV_TABS.map((t) => t.id),
    ['overview', 'map', 'access', 'settings'],
  )
})

test('#17585 / D19 Option A: Settings sidebar has exactly 4 canonical sections', () => {
  assert.deepEqual(
    SETTINGS_SECTIONS.map((s) => s.label),
    ['Integrations', 'Billing & Usage', 'General & Policies', 'Security & Audit'],
  )
})

test('#17585: Graphs & Access sub-tabs adapt by tier', () => {
  assert.equal(isAdvancedPermissionsTier({ tier: 'free' }), false)
  assert.equal(isAdvancedPermissionsTier({ tier: 'solo' }), false)
  assert.equal(isAdvancedPermissionsTier({ tier: 'pro' }), false)
  assert.equal(isAdvancedPermissionsTier({ tier: 'team' }), true)
  assert.equal(isAdvancedPermissionsTier({ tier: 'enterprise' }), true)
  assert.equal(isAdvancedPermissionsTier({ tier: 'pro' }, true), true)

  assert.deepEqual(accessSubTabsForTier({ tier: 'free' }), ACCESS_SUBTABS_STANDARD)
  assert.deepEqual(accessSubTabsForTier({ tier: 'solo' }), ACCESS_SUBTABS_STANDARD)
  assert.deepEqual(accessSubTabsForTier({ tier: 'pro' }), ACCESS_SUBTABS_BUILDER)
  assert.deepEqual(accessSubTabsForTier({ tier: 'team' }), ACCESS_SUBTABS_ADVANCED)
  assert.deepEqual(accessSubTabsForTier({ tier: 'team' }, { isOwnerAdmin: false }), ACCESS_SUBTABS_ADVANCED_MEMBER)
  assert.deepEqual(accessSubTabsForTier({ tier: 'enterprise' }), ACCESS_SUBTABS_ADVANCED)
})

test('#17585: legacy tab names and hashes resolve cleanly without breaking bookmarks', () => {
  assert.deepEqual(normalizeNavTarget('billing'), { tab: 'settings', settingsSection: 'billing', legacy: true })
  assert.deepEqual(normalizeNavTarget('keys'), { tab: 'access', accessSubTab: 'agents', legacy: true })
  assert.deepEqual(normalizeNavTarget('graphs'), { tab: 'access', accessSubTab: 'graphs', legacy: true })
  assert.deepEqual(normalizeNavTarget('members'), { tab: 'access', accessSubTab: 'people', legacy: true })

  assert.deepEqual(resolveDashboardHash('#/billing'), { tab: 'settings', settingsSection: 'billing', legacy: true })
  assert.deepEqual(resolveDashboardHash('#/keys'), { tab: 'access', accessSubTab: 'agents', legacy: true })
  assert.deepEqual(resolveDashboardHash('#/graphs'), { tab: 'access', accessSubTab: 'graphs', legacy: true })
  assert.deepEqual(resolveDashboardHash('#/members'), { tab: 'access', accessSubTab: 'people', legacy: true })
  assert.deepEqual(resolveDashboardHash('#/settings/sessions'), {
    tab: 'map',
    knowledgeSources: true,
    sectionId: KNOWLEDGE_SOURCES_SECTION_ID,
    legacy: true,
  })
  assert.deepEqual(resolveDashboardHash('#/settings/uploads'), {
    tab: 'map',
    knowledgeSources: true,
    sectionId: KNOWLEDGE_SOURCES_SECTION_ID,
    legacy: true,
  })
  assert.deepEqual(resolveDashboardHash('#settings-capture-heading'), {
    tab: 'map',
    knowledgeSources: true,
    sectionId: KNOWLEDGE_CAPTURED_SESSIONS_SECTION_ID,
    legacy: true,
  })
  assert.deepEqual(resolveDashboardHash('#knowledge-captured-sessions-heading'), {
    tab: 'map',
    knowledgeSources: true,
    sectionId: KNOWLEDGE_CAPTURED_SESSIONS_SECTION_ID,
    legacy: false,
  })
  assert.deepEqual(resolveDashboardHash(`#${KNOWLEDGE_SOURCES_SECTION_ID}`), {
    tab: 'map',
    knowledgeSources: true,
    sectionId: KNOWLEDGE_SOURCES_SECTION_ID,
  })
  const sourcesDefault = resolveDashboardHash('#/map/sources')
  assert.equal(sourcesDefault.tab, 'map')
  assert.equal(sourcesDefault.knowledgeSources, true)
  assert.equal(sourcesDefault.sectionId, KNOWLEDGE_SOURCES_SECTION_ID)
  assert.equal(sourcesDefault.mapRoute.kind, 'sources')
  assert.equal(sourcesDefault.mapRoute.graphId, null)

  // Round 8 P1: #/map/sources?graph=... and #/knowledge/sources?graph=... preserve graphId
  const sourcesWithGraph = resolveDashboardHash('#/map/sources?graph=g_bbbbbbbbbbbbbbbb')
  assert.equal(sourcesWithGraph.tab, 'map')
  assert.equal(sourcesWithGraph.knowledgeSources, true)
  assert.equal(sourcesWithGraph.sectionId, KNOWLEDGE_SOURCES_SECTION_ID)
  assert.equal(sourcesWithGraph.mapRoute.kind, 'sources')
  assert.equal(sourcesWithGraph.mapRoute.graphId, 'g_bbbbbbbbbbbbbbbb')

  const knowledgeSourcesWithGraph = resolveDashboardHash('#/knowledge/sources?graph=g_cccccccccccccccc')
  assert.equal(knowledgeSourcesWithGraph.tab, 'map')
  assert.equal(knowledgeSourcesWithGraph.knowledgeSources, true)
  assert.equal(knowledgeSourcesWithGraph.mapRoute.kind, 'sources')
  assert.equal(knowledgeSourcesWithGraph.mapRoute.graphId, 'g_cccccccccccccccc')
  assert.deepEqual(resolveDashboardHash('#/profile/agents'), {
    tab: 'profile',
    profileSection: 'agents',
    sectionId: PROFILE_AGENTS_SECTION_ID,
  })

  // Existing #/map/* deep links remain intact
  const goalLink = resolveDashboardHash('#/map/goals/g-123')
  assert.equal(goalLink.tab, 'map')
  assert.equal(goalLink.knowledgeSources, false)
  assert.equal(goalLink.mapRoute.kind, 'goals')
  assert.equal(goalLink.mapRoute.id, 'g-123')
})

test('#17585: buildDashboardHash emits canonical URLs', () => {
  assert.equal(buildDashboardHash({ tab: 'overview' }), '#/overview')
  assert.equal(buildDashboardHash({ tab: 'map', knowledgeSources: true }), KNOWLEDGE_SOURCES_HASH)
  assert.equal(buildDashboardHash({ tab: 'access', accessSubTab: 'graphs' }), '#/access')
  assert.equal(buildDashboardHash({ tab: 'access', accessSubTab: 'agents' }), '#/access/agents')
  assert.equal(buildDashboardHash({ tab: 'settings', settingsSection: 'billing' }), '#/settings/billing')
  assert.equal(buildDashboardHash({ tab: 'profile', profileSection: 'agents' }), '#/profile/agents')
})
