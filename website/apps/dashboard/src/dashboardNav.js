// dashboardNav.js — Stage 5 (#17585 / D18 / D19 Option A):
// Canonical 4-tab top-level navigation (Overview, Knowledge, Graphs & Access,
// Settings) + Profile ▾ (incl. Connected Agents) and full legacy hash/tab
// redirect support so existing bookmarks, deep links, and internal triggers
// never break.
//
// Pure (no React, no DOM) so `node --test` unit-tests every route & redirect.

import { parseMapHash } from './workspaceRoute.js'
import { MEMORY_SOURCES_SECTION_ID } from './overviewEmptyAction.js'

export const TOP_NAV_TABS = Object.freeze([
  Object.freeze({ id: 'overview', label: 'Overview', dataTab: 'overview' }),
  Object.freeze({ id: 'map', label: 'Knowledge', dataTab: 'map' }),
  Object.freeze({ id: 'access', label: 'Graphs & Access', dataTab: 'access' }),
  Object.freeze({ id: 'settings', label: 'Settings', dataTab: 'settings' }),
])

export const SETTINGS_SECTIONS = Object.freeze([
  Object.freeze({ id: 'integrations', label: 'Integrations' }),
  Object.freeze({ id: 'billing', label: 'Billing & Usage' }),
  Object.freeze({ id: 'general', label: 'General & Policies' }),
  Object.freeze({ id: 'security', label: 'Security & Audit' }),
])

export const ACCESS_SUBTABS_STANDARD = Object.freeze([
  Object.freeze({ id: 'graphs', label: 'Graphs' }),
  Object.freeze({ id: 'agents', label: 'Agents & Keys' }),
])

export const ACCESS_SUBTABS_BUILDER = Object.freeze([
  Object.freeze({ id: 'graphs', label: 'Graphs' }),
  Object.freeze({ id: 'agents', label: 'Agents & Keys' }),
  Object.freeze({ id: 'people', label: 'Collaborators' }),
])

export const ACCESS_SUBTABS_ADVANCED = Object.freeze([
  Object.freeze({ id: 'graphs', label: 'Graphs & Spaces' }),
  Object.freeze({ id: 'people', label: 'People & Groups' }),
  Object.freeze({ id: 'agents', label: 'Agents & Keys' }),
  Object.freeze({ id: 'activity', label: 'Activity' }),
])

export const KNOWLEDGE_SOURCES_HASH = '#/map/sources'
export const KNOWLEDGE_SOURCES_SECTION_ID = 'knowledge-sources-heading'
export const KNOWLEDGE_CAPTURED_SESSIONS_SECTION_ID = 'knowledge-captured-sessions-heading'
export const PROFILE_AGENTS_SECTION_ID = 'profile-connected-agents'

const VALID_SETTINGS_SECTIONS = new Set(SETTINGS_SECTIONS.map((s) => s.id))
const VALID_ACCESS_SUBTABS = new Set(['graphs', 'agents', 'people', 'activity'])

/**
 * Whether this Organization uses Team/Enterprise Advanced Permission Management.
 */
export function isAdvancedPermissionsTier(team, permEntitled = false) {
  if (permEntitled === true) return true
  const tier = String(team?.tier || '').trim().toLowerCase()
  return tier === 'team' || tier === 'enterprise'
}

export const ACCESS_SUBTABS_ADVANCED_MEMBER = Object.freeze([
  Object.freeze({ id: 'graphs', label: 'Graphs & Spaces' }),
  Object.freeze({ id: 'people', label: 'People & Groups' }),
  Object.freeze({ id: 'agents', label: 'Agents & Keys' }),
])

/**
 * Whether the Collaborators sub-tab should appear in Graphs & Access on
 * non-advanced tiers (Builder / `pro`, or when an org already has >1 member).
 */
export function accessSubTabsForTier(
  team,
  { permEntitled = false, permUnsupported = false, memberCount = 0, isOwnerAdmin = true } = {},
) {
  if (!permUnsupported && isAdvancedPermissionsTier(team, permEntitled)) {
    return isOwnerAdmin ? ACCESS_SUBTABS_ADVANCED : ACCESS_SUBTABS_ADVANCED_MEMBER
  }
  const tier = String(team?.tier || '').trim().toLowerCase()
  if (tier === 'pro' || tier === 'builder' || tier === 'team' || tier === 'enterprise' || memberCount > 1) {
    return ACCESS_SUBTABS_BUILDER
  }
  return ACCESS_SUBTABS_STANDARD
}

/**
 * Normalize a tab name (including legacy pre-#17585 tab IDs like 'keys',
 * 'graphs', 'members', 'billing') into the canonical 4-tab + sub-section tuple.
 */
export function normalizeNavTarget(rawTab, opts = {}) {
  const key = String(rawTab || '').trim().toLowerCase()
  switch (key) {
    case 'overview':
      return { tab: 'overview' }
    case 'map':
    case 'knowledge':
      return {
        tab: 'map',
        knowledgeSources: Boolean(opts.knowledgeSources),
      }
    case 'access':
      return {
        tab: 'access',
        accessSubTab: VALID_ACCESS_SUBTABS.has(opts.accessSubTab) ? opts.accessSubTab : 'graphs',
      }
    case 'graphs':
      return { tab: 'access', accessSubTab: 'graphs', legacy: true }
    case 'keys':
    case 'agents':
      return { tab: 'access', accessSubTab: 'agents', legacy: true }
    case 'members':
    case 'people':
      return { tab: 'access', accessSubTab: 'people', legacy: true }
    case 'billing':
      return { tab: 'settings', settingsSection: 'billing', legacy: true }
    case 'settings':
      return {
        tab: 'settings',
        settingsSection: VALID_SETTINGS_SECTIONS.has(opts.settingsSection)
          ? opts.settingsSection
          : 'integrations',
      }
    case 'profile':
      return {
        tab: 'profile',
        profileSection: opts.profileSection === 'agents' ? 'agents' : 'login',
      }
    default:
      return null
  }
}

/**
 * Resolve any URL hash (canonical or legacy) to a structured navigation target.
 * Returns null when the hash is empty or unrecognized (e.g. OAuth fragments).
 */
export function resolveDashboardHash(rawHash) {
  if (typeof rawHash !== 'string') return null
  const h = rawHash.trim()
  if (!h) return null

  // Section anchors & legacy Settings sub-anchors
  if (h === `#${MEMORY_SOURCES_SECTION_ID}` || h === '#settings-github-heading') {
    return { tab: 'settings', settingsSection: 'integrations', sectionId: h.slice(1) }
  }
  if (h === '#settings-setup-guide-heading' || h === '#settings-packs-heading') {
    return { tab: 'settings', settingsSection: 'general', sectionId: h.slice(1) }
  }
  if (h === `#${KNOWLEDGE_CAPTURED_SESSIONS_SECTION_ID}` || h === '#settings-capture-heading') {
    return {
      tab: 'map',
      knowledgeSources: true,
      sectionId: KNOWLEDGE_CAPTURED_SESSIONS_SECTION_ID,
      legacy: h === '#settings-capture-heading',
    }
  }
  if (h === `#${KNOWLEDGE_SOURCES_SECTION_ID}`) {
    return {
      tab: 'map',
      knowledgeSources: true,
      sectionId: KNOWLEDGE_SOURCES_SECTION_ID,
    }
  }
  if (h === `#${PROFILE_AGENTS_SECTION_ID}`) {
    return { tab: 'profile', profileSection: 'agents', sectionId: PROFILE_AGENTS_SECTION_ID }
  }

  if (!h.startsWith('#/')) return null
  const body = h.slice(2).split('?')[0]
  const parts = body.split('/').filter(Boolean).map((p) => p.toLowerCase())
  if (parts.length === 0) return null

  const [root, sub] = parts

  // Knowledge → Sources deep links (plus legacy #/settings/sessions & #/settings/uploads)
  if ((root === 'map' || root === 'knowledge') && sub === 'sources') {
    const mapRoute = parseMapHash(h) || { kind: 'sources', id: null }
    return {
      tab: 'map',
      knowledgeSources: true,
      mapRoute,
      sectionId: KNOWLEDGE_SOURCES_SECTION_ID,
    }
  }
  if (root === 'settings' && (sub === 'sessions' || sub === 'uploads')) {
    return {
      tab: 'map',
      knowledgeSources: true,
      sectionId: KNOWLEDGE_SOURCES_SECTION_ID,
      legacy: true,
    }
  }

  // Standard Map deep links (#/map/*, #/workspace/*)
  const mapRoute = parseMapHash(h)
  if (mapRoute) {
    return { tab: 'map', mapRoute, knowledgeSources: false }
  }
  if (root === 'knowledge') {
    return { tab: 'map', mapRoute: { kind: 'index', id: null }, knowledgeSources: false }
  }

  // Canonical + legacy top-level routes
  if (root === 'overview') return { tab: 'overview' }
  if (root === 'access') {
    const mappedSub = sub === 'keys' ? 'agents'
      : sub === 'members' || sub === 'groups' ? 'people'
        : sub === 'spaces' ? 'graphs'
          : VALID_ACCESS_SUBTABS.has(sub) ? sub : 'graphs'
    return { tab: 'access', accessSubTab: mappedSub }
  }
  if (root === 'graphs') return { tab: 'access', accessSubTab: 'graphs', legacy: true }
  if (root === 'keys') return { tab: 'access', accessSubTab: 'agents', legacy: true }
  if (root === 'members') return { tab: 'access', accessSubTab: 'people', legacy: true }
  if (root === 'billing') return { tab: 'settings', settingsSection: 'billing', legacy: true }
  if (root === 'settings') {
    const section = VALID_SETTINGS_SECTIONS.has(sub) ? sub : 'integrations'
    return { tab: 'settings', settingsSection: section }
  }
  if (root === 'profile') {
    return {
      tab: 'profile',
      profileSection: sub === 'agents' || sub === 'connected-agents' ? 'agents' : 'login',
      sectionId: sub === 'agents' || sub === 'connected-agents' ? PROFILE_AGENTS_SECTION_ID : undefined,
    }
  }
  return null
}

/**
 * Build the canonical URL hash for the current navigation state.
 */
export function buildDashboardHash({
  tab = 'overview',
  accessSubTab = 'graphs',
  settingsSection = 'integrations',
  profileSection = 'login',
  knowledgeSources = false,
} = {}) {
  if (tab === 'map') {
    return knowledgeSources ? KNOWLEDGE_SOURCES_HASH : '#/map'
  }
  if (tab === 'access') {
    return accessSubTab && accessSubTab !== 'graphs' ? `#/access/${accessSubTab}` : '#/access'
  }
  if (tab === 'settings') {
    return settingsSection && settingsSection !== 'integrations'
      ? `#/settings/${settingsSection}`
      : '#/settings'
  }
  if (tab === 'profile') {
    return profileSection === 'agents' ? '#/profile/agents' : '#/profile'
  }
  return '#/overview'
}
