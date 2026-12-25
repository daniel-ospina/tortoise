// #17319 (Wave 4A): per-repository -> target-graph routing helpers.
//
// Pure (no React) so the node test lane can pin the option derivation and the
// canonical-key map updates the Data sources GitHub panel sends to
// PUT /v1/onboarding/github/repo-routing. A graph option value is always the
// real bindable id (`stable_id || graph_id`), never the literal "default"
// sentinel (server rejects it per #10180); only active graphs are offered.
import { keyGraphOptions } from './keyScope.js'

export function repoRoutingGraphOptions(graphs) {
  return keyGraphOptions(graphs)
}

export function repoRoutingEnabled(graphs) {
  return repoRoutingGraphOptions(graphs).length > 1
}

function normalizeMap(map) {
  return map && typeof map === 'object' && !Array.isArray(map) ? map : {}
}

// The server stores canonical lowercase `owner/repo` keys; the panel lists
// SHORT repo names and may not carry the GitHub org. Match an existing stored
// key by full form when the org is known, else by the `/repo` suffix, and fall
// back to the short name (the server canonicalizes it on save).
export function repoRoutingKeyForShort(map, shortRepo, org) {
  const m = normalizeMap(map)
  const keys = Object.keys(m)
  const repo = String(shortRepo || '').trim()
  const lower = repo.toLowerCase()
  const orgText = String(org || '').trim()
  if (orgText) {
    const full = `${orgText}/${repo}`.toLowerCase()
    const exact = keys.find((k) => k.toLowerCase() === full)
    if (exact) return exact
  }
  const suffix = `/${lower}`
  const suffixHit = keys.find((k) => k.toLowerCase().endsWith(suffix))
  if (suffixHit) return suffixHit
  return orgText ? `${orgText}/${repo}` : repo
}

export function repoRoutingTargetForShort(map, shortRepo, org) {
  const m = normalizeMap(map)
  const value = m[repoRoutingKeyForShort(m, shortRepo, org)]
  return typeof value === 'string' ? value : ''
}

export function nextRepoRoutingMap(current, { repo, org, graphId }) {
  const m = normalizeMap(current)
  const key = repoRoutingKeyForShort(m, repo, org)
  const next = { ...m }
  if (graphId) next[key] = graphId
  else delete next[key]
  return next
}
