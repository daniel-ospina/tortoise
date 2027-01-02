import React from 'react'
import { createRoot } from 'react-dom/client'
import './index.css'
import { parseMapHash, buildMapHash, savePendingMapHash, resolveInitialMapRoute } from './workspaceRoute.js'
import { MapView } from './MapView.jsx'
import { PermissionsPanel, withIssuedKey } from './PermissionsPanel.jsx'
import { HostedConnectorsPanel } from './HostedConnectorsPanel.jsx'
import { DocumentUpload } from './DocumentUpload.jsx'
import {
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
import { PermissionMatrix } from './PermissionMatrix.jsx'
import {
  apiKeyPayloadFromMatrix,
  canonicalGraphId,
  emptyCaps,
  validateApiKeyMatrix,
} from './permissionMatrixModel.js'
import { ExportDialog, executeExportDownload } from './ExportDialog.jsx'
import { useConnectedAgentsSession } from './ConnectedAgentsPanel.jsx'
import {
  AccessActivityPanel,
  OrgAgentsDirectoryPanel,
  PeopleGroupsMatrixPanel,
  SpacesAccessPanel,
  usePermissionsData,
} from './AdvancedPermissionsHub.jsx'
import {
  CompactIntegrationsDirectory,
  ConnectDataSourceModal,
  buildCompactIntegrationRows,
} from './SettingsIntegrationsMenu.jsx'
import {
  parseHostedConnectorReturn,
  peekHostedOAuthTx,
  stripHostedConnectorHash,
  stripHostedConnectorParams,
} from './hostedConnectors.js'
// #1623: plan display data (build-time import of product/pricing.json).
// #4336: TIER_LABELS is the display-name map; its parity against
// product.html's `labels` map is pinned by tests/test_website_static.py.
import { LIMIT_CONTACT, withLimitContact } from './limitContact.js'
import { planOptions, STATUS_LABELS, TIER_LABELS } from './pricing.js'
// #4639: paid-tier suppression for the header and the narrowed upgrade-nudge
// gate for the error banner — pure, node --test unit-tested (upsellGate.test.js).
import { errorMessage, headerUpgradeEligible, nudgeRoute, shouldNudgeUpgrade } from './upsellGate.js'
// #4331/#17106: next-plan resolution + graduated bar colour stay shared with
// the node-usage module; the Billing usage card's plan-dimension derivations
// (ingest tokens, storage, accelerated recall) are pure and unit-tested.
import { nextUpgradePlan, nodeBarColor } from './nodeUsage.js'
import { ingestUsage, recallNudge, recallUsage, storageUsage } from './billingUsage.js'
import {
  CANONICAL_MCP_URL, CAPTURE_OPT_IN_LINE, HARNESS_CAPTURE_REQUIRES_OPT_IN, HARNESS_CONTINUE_LABEL, HARNESS_COPY_LABEL, HARNESS_FAMILIES, HARNESS_INSTALL, HARNESS_INTRO, HARNESS_NAMES, HARNESS_OAUTH, HARNESS_OAUTH_FIRST, HARNESS_ORDER, HARNESS_PERSIST, HARNESS_RECORDER, HARNESS_SELF_INSTALL, HARNESS_SKILLS, HARNESS_SKILLLESS, HARNESS_SKILLS_IN_PROMPT, HARNESS_SKILLS_IN_STEPS, HARNESS_STEPS, SKILL_ARCHIVE_NAMES, analyticsHarnessOf, allMcpKeyless, canObserveHarness, connectKeyBlockLeaf, groupOwnsKeyAffordance, harnessDisplayName, localLaneKeyOwner, harnessFamilyOf, harnessMcpKeyless, localLaneSelected, nextWizardFamilyOpen, recordingBlockLeaf, skillArchiveUrl,
} from './harnesses.js'
// #4880/#4365: the wizard's agent-facing copy is a RENDERED value the guards
// assert — main.jsx is JSX and cannot be imported by `node --test`, so parsing
// it as source is the mechanism that produced five false greens.
import { COPY_PROMPT_LABEL, DECIDE_PAYOFF_NOTE, DECIDE_PROMPT_OPTIONS, HARNESS_DIAGNOSTIC_PROMPT, LOCAL_CAPTURE_NOTES, OAUTH_FIRST_NOTES, WIZARD_CAPTIONS, WIZARD_LEDE, localCaptureSetupText, wizardPromptText, wizardWorkflowsText } from './wizardPrompts.js'
// #1728 Slice 3 (Tasks 16-17): the SHARED 4-state capture-status derivation
// (off → install-pending → waiting → active, probe-driven) — pure, node --test
// unit-tested (captureStatus.test.js). #1927: the re-ask gate predicate was
// removed with the consent gate (default-ON, ToS-covered).
import { harnessConnectionEvidence } from './captureStatus.js'
// #14907 wave 3: the harness page's BOUNDED poll contract — pure state, unit-tested on
// a fake clock (wizardPoll.test.js), because "≤ N reads over time" cannot be pinned
// as source text.
import { HARNESS_POLL, makeBoundedPoller } from './wizardPoll.js'
// #4915: the per-harness rows are their own module so the DOM lane
// (captureRowsDom.test.jsx, #14907) can render them; main.jsx cannot be imported
// by a test (it mounts the whole application at module scope).
import { HarnessStatusCard } from './harnessStatusCard.jsx'
import { useNavOverflowFade } from './navOverflowFade.js'
import { OrganizationLoading } from './OrganizationLoading.jsx'
import { InlineSpinner } from './LoadingIndicator.jsx'
import { WizardAttribution } from './WizardAttribution.jsx'
import { startOnboardingWebsite, useOnboardingWebsite } from './onboardingWebsite.js'
import { validateWebsiteSeedInput } from './websiteSeed.js'
import { FirstActions } from './FirstActions.jsx'
// #16045: the integration-tile tooltip dismiss/rearm state machine, extracted
// from `MemorySources` so the DOM lane can EXECUTE it (the static pins can see
// the structure — `role="tooltip"`, the `aria-describedby` id — never the
// hover/leave/focus/blur/Escape behaviour).
import { useIntegrationTooltip } from './integrationTooltip.js'
import { feedStateOf } from './securityAlerts.js'
// #14686: the alerts are CHROME, not page content — a bell in the header with a
// ledger that unfolds from it (the panel this replaces rendered inside <main>,
// above the overview grid, which is the defect the owner reported).
import { NotificationBell } from './notificationPanel.jsx'
import { setupGuide } from './setupGuide.js'
// #2005 (W9): the resume/entry-step derivation shared by the wizard's re-entry
// doors — ONE function so the Setup pill, the re-entry card and the Settings
// Setup guide cannot drift from each other (or from the card the user read).
import { resumeStep } from './wizardResume.js'
// #2000 (W4): the Overview calm — EXACTLY 3 elements (connection status,
// memory digest, next action), zero toggles. Pure derivations, node --test
// unit-tested (overview.test.js).
import { overviewConnection, overviewDigest, overviewNextAction } from './overview.js'
// #4646: the ONE observed-connection predicate, shared with the Overview's
// connection card (connectionObservation.js). The wizard and the card state the
// same server fact and must not each re-decide it.
import { harnessConnectionObserved, harnessNameList, harnessNotSeenLine, harnessSeenLine } from './connectionObservation.js'
// #3890: the D5 empty state's ONE primary action (a real link to the live
// home of the four source toggles — Settings → Memory sources), the
// hash→tab deep-link resolver, and the focus mover. Extracted so the suite
// can RENDER the live action (react-dom/server) and execute the handler
// instead of grepping source text.
import { OverviewEmptyActions, GraphMissingEmptyStateActions, SDK_DOCS_HREF, resolveSectionHash, focusDeepLinkTarget } from './overviewEmptyAction.js'
// #3729: the member empty-state key note — the key requirement stated as
// CONDITIONAL plus the chooser-reachable key-less route, extracted as a
// createElement component so the suite RENDERS it (react-dom/server) instead
// of grepping the two inline strings (onboardingEmptyStateKeyNote.test.js).
// #4637: the OWNER note and the five empty-state lead-ins live in the same
// module — the lead-in is where the chooser route is named, so the owner arms
// consume the same lead-in constants the member arms do instead of deciding for
// themselves what the fork offers.
import { MemberEmptyStateKeyNote, OwnerEmptyStateKeyNote, ownerCardProps, keyTabAffordance, graphMissingCta,
  REENTRY_BUILD_LEAD_IN, REENTRY_SELF_LEAD_IN, REENTRY_KEYED_LEAD_IN,
  GRAPH_MISSING_BUILD_LEAD_IN, GRAPH_MISSING_SELF_LEAD_IN } from './onboardingEmptyStateKeyNote.js'
// #1997 (W1): the human onboarding steps — pure structure + copy + fork
// options + org-name validation, node --test unit-tested (wizardFlow.test.js).
import { WIZARD_STEPS, WIZARD_FORK_OPTIONS, resolveBuildCatalog, orgNameError, normalizeOrgName, orgNameCollisionPrefix, durableKeyName, wizardStageLabel, wizardStepSub, wizardStepAnnouncement, forkAnswerChangeable, attributionEligible, attributionAwaitingStatus, attributionOrgCompleted } from './wizardFlow.js'
import { useWizardAttributionStatus } from './wizardAttributionStatus.js'
// #3513 (epic #1714 R1): the integration tile inventory + the grid's pure
// presentation rules (order, the coming-soon bound, state-bearing aria-labels,
// the monogram fallback). node --test unit-tested (integrationsGrid.test.js).
import {
  CATALOG_ALL, CATALOG_CLEAR_FILTERS_LABEL, CATALOG_HEADING,
  CATALOG_SEARCH_LABEL,
  COMING_SOON_DIALOG_BODY, COMING_SOON_DIALOG_TITLE,
  DATA_SOURCES_ORDER, INTEGRATION_STATE, INTEREST_STATE,
  catalogAnnouncement, catalogCategoriesFor, comingSoonShowMoreLabel, comingSoonTiles,
  filterCatalogTiles, orderedTiles, tileActionLabel, tileAriaLabel, tileByKey,
  tileMark, tileStatus, visibleComingSoon,
} from './integrationsGrid.js'
// #3514 / #15900: the one-click interest client — Organization-pinned POST/GET,
// strict confirmation, background reconciliation and session-shared identity.
import {
  DEMAND_ATTEMPT_STORAGE_PREFIX, DEMAND_HISTORY_PARTIAL_COPY, DEMAND_SURFACE_SETTINGS,
  DEMAND_SURFACE_WIZARD, createDemandSession, demandAccessCopy, demandHistoryStatus,
  demandInterestPending, demandInterestState, demandRecordedCopy, demandUnconfirmedCopy,
  readDemand, recordDemand, refreshDemandHistory, runDemandInterest,
} from './demandCapture.js'
// #1894: indexed-state + job-progress derivations — pure, node --test
// unit-tested (memorySourcesStatus.test.js).
import { docsIndexedLabel, docsSourceOn, formatRelativeTime, issuesSourceOn, jobStatusLine } from './memorySourcesStatus.js'
// #1843 Slice 2b: org-level GitHub issue impact-analysis settings (pure,
// node --test unit-tested) — hydration/validation/serialization + job counters.
import {
  ISSUE_ANALYSIS_DEFAULT_SETTINGS,
  ISSUE_ANALYSIS_MAX_WINDOW_DAYS,
  ISSUE_ANALYSIS_MIN_WINDOW_DAYS,
  ISSUE_ANALYSIS_WINDOW_CHOICES,
  applyWindowChoice,
  choicePreservingCustom,
  hydrateIssueAnalysisSettings,
  jobAnalysisSummary,
  mergeIssueAnalysisWithHydrated,
  normalizeIssueAnalysisSettings,
  parseWindowDaysInput,
  serializeIssueAnalysisSettings,
  windowChoiceFor,
} from './issueAnalysisSettings.js'

const ISSUE_ANALYSIS_DEFAULT_WIRE_JSON = JSON.stringify(
  serializeIssueAnalysisSettings(ISSUE_ANALYSIS_DEFAULT_SETTINGS))
// #1708 D8: pure session-key predicates extracted to sessionKey.js (node --test
// unit-tested). #2166 + #2426: isManagedKey selects the durable product keys
// the API Keys page shows — bootstrap session credentials excluded, expiring
// durable keys (a #2426 mint with a chosen lifetime) INCLUDED. #2246
// (ADR-010): the held-key machinery (isActiveKey, isSessionKey,
// classifyHeldKey, heldKeyClearState, nextRegenInstallState,
// probeClassifyStoredKey) was deleted — the browser never holds an API key in
// session mode; durableConnectKey + usableDurableRows resolve the connect
// step's gate from the keys-table rows (Never-keys-only embed policy, #2426
// decision 2).
import { isManagedKey, durableConnectKey, connectKeyGate, keyDisplayName, revealablePlaintext, revealableMintPlaintext, heldRowEmbeddable } from './sessionKey.js'
// #3874: the org's API-key allowance as the SERVER states it — the pre-cap
// line + the at-cap notices derive from one server field so they cannot
// desync, and no client-side number is ever fabricated.
import { allowanceLine, upgradeNoticeFrom, rotateCapNoticeFrom, existingKeyNoteFrom, capRevokeFirstClause, apiKeyStatus } from './keyAllowance.js'
// #4335: the billing CTA's honest-unavailable derivation — one pure source so
// the three render sites cannot drift (see billingCta.js).
import { COMPARE_PLANS_URL, CHECKOUT_UNAVAILABLE_REASON, checkoutCtaFor, capNoticeUpgrade, headerUpgradeCta } from './billingCta.js'
import {
  BACKUP_LOADING_FLOOR_MS,
  canManageGraphKeys,
  deleteTypedMatches,
  graphAutoInjectBody,
  graphAutoInjectLabel,
  graphAutoInjectState,
  graphBackupCellState,
  graphBackupSummary,
  graphCanDelete,
  graphKeyApiId,
  graphKeyPanelEmptyLine,
  graphKeysSuppressed,
  graphMintBody,
  graphRecordingBody,
  graphRecordingLabel,
  graphRecordingState,
  graphsMeter,
  sortedGraphRows,
  sortedTrashRows,
  teamAutoInjectEnabled,
  teamBackupsEnabled,
  tierCreateLocked,
  TRASH_GRACE_DAYS,
  trashDaysLeft,
  trashEraseLabel,
} from './graphs.js'
// #17319 (Wave 4A): per-repository target-graph routing helpers (pure).
import {
  nextRepoRoutingMap,
  repoRoutingEnabled,
  repoRoutingGraphOptions,
  repoRoutingTargetForShort,
} from './repoGraphRouting.js'
// #17295 (Wave 0): key access/graph scope derivations (pure, node --test).
import {
  KEY_ACCESS_READWRITE,
  KEY_ACCESS_READONLY,
  KEY_GRAPH_ALL,
  KEY_READS_ALL,
  KEY_READS_NONE,
  KEY_READS_SELECTED,
  KEY_WRITES_NONE,
  keyAccessLabel,
  keyAlsoReadsGraphs,
  keyGraphLabel,
  keyGraphOptions,
  keyMintPayload,
  keyPermissions,
  keyScopePayload,
  keySummaryLine,
  keyWriteGraphOptions,
} from './keyScope.js'
// #2728: per-graph pack selection — the Configured-packs home + modal. Every
// decision the surface makes that can be a pure function lives in packs.js
// (node --test unit-tested — packs.test.js); the server contract it renders is
// GET/PUT /v1/graphs/{graph_id}/packs.
import {
  PACK_CONSEQUENCE,
  PACK_SETTINGS_SECTION_ID,
  addListEmptyLine,
  addToDraft,
  addableFromDraft,
  defaultPacksGraphId,
  draftFromBody,
  draftIsDirty,
  draftRows,
  graphLabel,
  packCountLine,
  packErrorState,
  packSaveBody,
  removeFromDraft,
  revisionMovedAfterSave,
  selectorGraphs,
  toggleDraftStatus,
  unconfiguredConsequence,
} from './packs.js'
// #1893: pure source-scope reconcile/serialize/job-body helpers (node --test
// unit-tested — sourceScope.test.js).
import {
  reconcileIssuesScope, reconcileDocsScope,
  serializeIssuesScope, serializeDocsScope,
  buildIssuesJobBody, buildDocsJobBody,
  shouldHydrate, shouldPersist, shouldResetBranch,
  REPO_SCOPE_ALL, REPO_SCOPE_SELECTED,
  repoScopeMode, isScopePersistable, toggleScopeRepo, canRunScopedIndex,
  repoScopeSummary, displayedReposCount,
} from './sourceScope.js'
// #1765: identity surface — pure predicates + presentational components
import { bannerShow, shouldRefetchOnFocus } from './identity.js'
import { RecoveryBanner, ProfileTab, ReauthDialog } from './profile.jsx' 
import { DeleteAccountSection } from './accountDeletion.js'
// #4946 item 3: the real GitHub disconnect control + its consequence copy. A
// createElement module so the dashboard suite can execute-render it.
import { GithubDisconnectControl } from './githubDisconnect.js'
// #2392: minimal a11y focus management for the dialog family — capture the
// opening trigger, restore focus to it on close (pure, node --test
// unit-tested — dialogFocus.test.js).
import { rememberFocusedTrigger, rememberRestoreTarget, restoreFocus, deferRestoreFocus, cancelDeferredRestore, containTabFocus, applyBackgroundInert, hasActiveInertModal, subscribeActiveInertModals } from './dialogFocus.js'
// #3501/#4054: the BFF session gate — the ONE place a `/api/session` response is
// interpreted, and the ONE place a redirect to /auth is authorized. Pure and
// node --test unit-tested (sessionGate.test.js). This is the client half of the
// #3485 remedy: 401 means signed out (may bounce), 503 means retryable
// (render an error, NEVER a redirect).
import { readSession, sessionGateAction } from './sessionGate.js'
// #3930: the bounce carried the search and hash but never the PATHNAME, so an
// unauthenticated deep link (/team?session_id=… — the Stripe return;
// /welcome?reset=… — the recovery panel) was returned to the app root. Pure,
// `node --test` unit-tested (authBounce.test.js), and mirrored by the /auth
// page's return-to allowlist.
import { authBounceTarget } from './authBounce.js'
// #1871: what the OAuth return for a LINK flow must do — commit or not, and what
// to tell the user. Pure and `node --test` unit-tested (linkReturn.test.js); the
// verdict exists because a link return is the one round-trip that must never
// continue under an account the user did not start from.
import { LINK_UID_KEY, linkReturnPlan } from './linkReturn.js'

// #3501: the dashboard talks to its OWN origin. `functions/api/v1/[[path]].ts`
// resolves the `__Host-session` cookie server-side and attaches the Bearer to
// the upstream `api.premiselabs.co` call; for the BFF session the browser never
// builds an Authorization header and holds no token.
const API_BASE = '/api'
// #3501: `sessionTokenRef` is a PRESENCE SENTINEL, not a credential. For the BFF
// session the browser holds exactly one credential — an HttpOnly `__Host-session`
// cookie it cannot read — and it rides every same-origin request automatically.
// The value is deliberately a stable constant (not a token) because several
// in-flight response staleness guards compare `sessionTokenRef.current` against
// a value captured before an await.
const SESSION_PRESENT = 'session'
// #2246 (ADR-010): KEY_STORAGE ('tortoise_api_key') is the legacy held-key
// slot. Session mode never reads or writes it — at most it is PURGED (the
// one-shot session-mount cleanup + logout wipe). Only removeItem remains in
// main.jsx (mintTripwire.test.js pins zero getItem/setItem).
const KEY_STORAGE = 'tortoise_api_key'
// #1148-ux: remember the last auth method so the login card can surface it
const LAST_AUTH_METHOD = 'tortoise_last_auth_method'
// #1082 (PR1): the pasted claim key must survive the OAuth redirect (same-tab
// PKCE round-trip). sessionStorage is origin-scoped and same-tab — NEVER put
// the key in `redirectTo` (GoTrue embeds it in the OAuth state URL → leak).
// #1082 review P1-2: the raw key lives ONLY in app-origin sessionStorage —
// never a cookie. Cross-origin claim INTENT (welcome/signin/signup on the
// tortoise origin must know a claim is in flight so they don't mint a stray
// team) travels as a NON-SECRET marker cookie (tt_claim_pending=1) — it
// carries no credential, only a routing signal.
const CLAIM_KEY_STORAGE = 'tt_claim_key'
const INVITE_TOKEN_STORAGE = 'tortoise.inviteToken'
const CLAIM_PENDING_COOKIE = 'tt_claim_pending'

// ── #2426: configurable API-key expiration (mint-time, market presets) ─────
// Owner decision ("copy what's common"): 30d (default) / 60d / 90d / 1y /
// Custom date / No expiration (Never). Presets travel as expires_in DAYS on
// the mint body (1-366, GitHub's ceiling — the server computes the absolute
// expires_at; the dual-param server path is avoided). Custom dates are
// converted to whole days from today and clamped to the same 1-366 window.
// Expiry is immutable after creation (Anthropic rule — no PATCH-expiry), so
// the UI only ever sets it at create/rotate time.
const KEY_EXPIRY_PRESETS = [
  { id: '30', label: '30 days' },
  { id: '60', label: '60 days' },
  { id: '90', label: '90 days' },
  { id: '365', label: '1 year' },
  { id: 'custom', label: 'Custom date…' },
  { id: 'never', label: 'No expiration' },
]
const KEY_MAX_EXPIRY_DAYS = 366
const KEY_SOON_DAYS = 14
const _MS_PER_DAY = 86400000
// #2479 code-review fix P2: named constant for max re-auth attempts (spec: 1)
const MAX_REAUTH_ATTEMPTS = 1
const REAUTH_EXCEEDED_MESSAGE = 'Re-authentication failed — try again later or contact support.'
// #3783 (review P2): how long the connect step waits on GET /v1/team/keys before
// its wait state becomes actionable. A request that never settles produces no
// rejection, so this bound is the only thing that turns a hang into a retry
// instead of an infinite "Checking…" (the dead end the failed-read fix closes).
const KEYS_LOAD_SLOW_MS = 12000

// Monochrome inline SVG icons for row actions and chrome (replacing the
// yellow OS emoji glyphs that rendered inconsistently across platforms).
const UI_ICON_PROPS = {
  width: 14,
  height: 14,
  viewBox: '0 0 24 24',
  fill: 'none',
  stroke: 'currentColor',
  strokeWidth: 1.8,
  strokeLinecap: 'round',
  strokeLinejoin: 'round',
  className: 'ui-icon',
  'aria-hidden': 'true',
}
function PencilIcon() {
  return (
    <svg {...UI_ICON_PROPS}>
      <path d="M12 20h9" />
      <path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4Z" />
    </svg>
  )
}
function TrashIcon() {
  return (
    <svg {...UI_ICON_PROPS}>
      <path d="M3 6h18" />
      <path d="M8 6V4h8v2" />
      <path d="M19 6l-1 14H6L5 6" />
      <path d="M10 11v6M14 11v6" />
    </svg>
  )
}
function LockIcon() {
  return (
    <svg {...UI_ICON_PROPS}>
      <rect x="4" y="10" width="16" height="11" rx="2" />
      <path d="M8 10V7a4 4 0 0 1 8 0v3" />
    </svg>
  )
}

// #2426: Custom date (YYYY-MM-DD) → whole days until that date, clamped to
// 1..366. Null when missing/invalid/out-of-range — the + New key button stays
// disabled until a valid Custom date is picked (never silently mint Never).
function expiryDaysFromDate(dateStr) {
  if (!dateStr) return null
  const t = Date.parse(`${dateStr}T00:00:00Z`)
  if (Number.isNaN(t)) return null
  const days = Math.ceil((t - Date.now()) / _MS_PER_DAY)
  return (days >= 1 && days <= KEY_MAX_EXPIRY_DAYS) ? days : null
}

// #2426: a key row's lifetime span in days (expires_at − created_at at
// mint-time), clamped 1..366 — rotate carries the span over to the
// replacement (Cloudflare 'resets relative to now' semantics; a key minted
// 30d ago expiring in 5d → a fresh 30d replacement). Null when the row
// never expires (Never stays Never) or the timestamps are unreadable.
function lifetimeDaysFromRow(row) {
  if (!row || !row.expires_at) return null
  const start = Date.parse(row.created_at || row.createdAt || '')
  const end = Date.parse(row.expires_at)
  if (Number.isNaN(start) || Number.isNaN(end)) return null
  const days = Math.round((end - start) / _MS_PER_DAY)
  if (days < 1) return null
  return Math.min(KEY_MAX_EXPIRY_DAYS, days)
}

// #2426: expiry display derivation for the keys-table Expires cell.
// Returns { text, cls, title }: never → plain 'Never'; past → terminal
// 'expired' (row stays listed — tombstone, DigitalOcean's delete-on-expire
// is the anti-pattern); ≤14d → absolute date + amber 'in N days'; else the
// absolute date. The server's expires_at is an exact mint-time timestamp,
// so a 30d key reads 'in 30 days' the day it is made (ceil keeps a
// partially-elapsed day from understating).
function fmtExpiry(iso, now = Date.now()) {
  if (!iso) return { text: 'Never', cls: '' }
  const t = Date.parse(iso)
  if (Number.isNaN(t)) return { text: String(iso), cls: '' }
  const dateText = new Date(t).toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' })
  const ms = t - now
  if (ms <= 0) return { text: 'expired', cls: 'expired', title: `Expired ${dateText}` }
  const days = Math.ceil(ms / _MS_PER_DAY)
  if (days <= KEY_SOON_DAYS) {
    return { text: `${dateText} · in ${days} day${days === 1 ? '' : 's'}`, cls: 'expiring', title: `Expires ${new Date(t).toLocaleString()}` }
  }
  return { text: dateText, cls: '', title: `Expires ${new Date(t).toLocaleString()}` }
}

// #2426: rotate confirm + show-once card share this human date string
// (absolute, locale-formatted) for an expiry instant.
function fmtExpiryDate(iso) {
  const t = Date.parse(iso)
  if (Number.isNaN(t)) return String(iso)
  return new Date(t).toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' })
}

// #2246 (PM-1): the destructive-key confirms (API-Keys revoke + rotate, and
// the per-graph panel revoke) name their target as "name · prefix · created"
// so a one-click action never silently kills an agent key the user cannot
// identify — rows are hash-only and names may be unset. ONE derivation for
// all three sites (the #2246 contract, not per-site copy).
function keyRowDisclosure(row, fallbackName) {
  const name = (row && row.name) || fallbackName || 'this API key'
  const prefix = (row && row.key_prefix)
    || String((row && (row.id || row.key_id)) || '').slice(0, 8)
  const createdIso = row && (row.created_at || row.createdAt)
  const created = createdIso && !Number.isNaN(Date.parse(createdIso))
    ? new Date(Date.parse(createdIso)).toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' })
    : ''
  return [name, prefix, created].filter(Boolean).join(' · ')
}


// #2002 (W6): pure captured-sessions view/delete derivations (node --test —
// capturedSessions.test.js) for the Settings Captured-sessions home.
import { removeSession } from './capturedSessions.js'
// #2001 (W5): the Setup-guide card mirror — ONE shared derivation
// (setupGuide.js, node --test) of the graph-held FLOW state. Renders the
// counted checklist (fork-aware), collapses when complete (status-driven,
// incl. grandfathered), DEGRADED when the server reports FLOW 'unavailable'
// (never a false checklist), LOADING during the fetch transient. The reentry
// card defers to this one (the wizard re-opens from the empty state only).
function SetupGuideCard({ state, loading, onResume }) {
  const g = setupGuide(state)
  if (loading) {
    return (
      <div className="card">
        <div className="card-val"><span className="skeleton" style={SKEL_VALUE} aria-hidden="true" /></div>
        <div className="card-label"><span className="skeleton" style={SKEL_LABEL} aria-hidden="true" /></div>
      </div>
    )
  }
  if (!state) {
    // #2000 (W4) review P2-2: onboarding fetch FAILED (state never landed,
    // loading done) → an honest error card — never a bare "0/0" checklist.
    return (
      <div className="card">
        <div className="card-val">—</div>
        <div className="card-label">Setup guide</div>
        <div className="setup-guide-degraded dim">Couldn't load setup status — refresh to retry.</div>
      </div>
    )
  }
  if (g.degraded) {
    return (
      <div className="card">
        <div className="card-val">Unavailable</div>
        <div className="card-label">Setup guide</div>
        <div className="setup-guide-degraded dim">Graph read failed — retry shortly</div>
      </div>
    )
  }
  if (g.collapsed) {
    return (
      <div className="card">
        <div className="card-val" aria-label="Setup complete">✓</div>
        <div className="card-label">Setup guide · complete</div>
      </div>
    )
  }
  return (
    <div className="card setup-guide-card">
      <div className="card-val">{g.done}/{g.total}</div>
      <div className="card-label">Setup guide{g.currentStep ? ` · next: ${g.rows.find((r) => r.id === g.currentStep)?.label || g.currentStep}` : ''}</div>
      <ul className="setup-guide-rows">
        {g.rows.map((r) => (
          <li key={r.id} className={r.done ? 'done' : ''} aria-label={`${r.label}${r.done ? ' — done' : ''}`}>
            {r.done ? '✓ ' : '· '}{r.label}{r.counted ? '' : ' (info)'}
          </li>
        ))}
      </ul>
      {/* #2000 (W4): mid-flight resume affordance — Settings owns the Setup
          guide home (DE2E-6); the resume button re-opens the wizard
          (idempotent-safe re-entry: org-create 409-advance + a fork replay is
          a 'same' 200). W9 owns the fork-aware step-MAPPED resume;
          W4 names the seam. */}
      {onResume && g.status === 'active' && (
        <div className="setup-guide-resume" style={{ marginTop: 10 }}>
          <button type="button" className="btn-primary small" onClick={onResume}>Resume setup →</button>
        </div>
      )}
    </div>
  )
}

// #2000 (W4): the calm Overview — EXACTLY 3 elements (DE2E-2: connection
// status, memory digest, next action), zero feature toggles, honest states
// (loading skeleton / unavailable on graph-down, never a fabricated digest
// or checklist). Derivation lives in overview.js (pure, node --test).
//
// A shared skeleton slot for the three elements (mirrors the old stat-card
// shimmer — no CLS while the fetch resolves).
function OverviewElementSkeleton({ label }) {
  return (
    <div className="card">
      <div className="card-val"><span className="skeleton" style={SKEL_VALUE} aria-hidden="true" /></div>
      <div className="card-label"><span className="skeleton" style={SKEL_LABEL} aria-hidden="true" /></div>
      <div className="card-label">{label}</div>
    </div>
  )
}

// Element 1 — connection status (agent reported in via the harness).
function OverviewConnectionCard({ state, loading }) {
  const c = overviewConnection(state)
  // failed-fetch honesty: state never landed → an error variant, never an
  // eternal skeleton (the old panel showed a refresh-to-retry card here).
  if (!state && !loading) {
    return (
      <div className="card overview-element" aria-label="Connection status">
        <div className="card-val">—</div>
        <div className="card-label">Connection status</div>
        <p className="overview-detail dim small" style={{ margin: '6px 0 0' }}>Couldn't load — refresh to retry.</p>
      </div>
    )
  }
  if (c.kind === 'loading') return <OverviewElementSkeleton label="Connection status" />
  return (
    <div className="card overview-element" aria-label="Connection status">
      <div className="card-val" style={c.kind === 'connected' ? { color: 'var(--green,#4ade80)' } : undefined}>{c.value}</div>
      <div className="card-label">Connection status</div>
      {c.detail && <p className="overview-detail dim small" style={{ margin: '6px 0 0' }}>{c.detail}</p>}
    </div>
  )
}

// Element 2 — memory digest (honest in-graph point count).
function OverviewDigestCard({ points }) {
  const d = overviewDigest(points)
  if (d.kind === 'unavailable') {
    return (
      <div className="card overview-element" aria-label="Memory digest">
        <div className="card-val">—</div>
        <div className="card-label">Memory digest</div>
        <p className="overview-detail dim small" style={{ margin: '6px 0 0' }}>{d.detail}</p>
      </div>
    )
  }
  return (
    <div className="card overview-element" aria-label="Memory digest">
      <div className="card-val">{d.value.toLocaleString()}</div>
      <div className="card-label">Memory digest</div>
      <p className="overview-detail dim small" style={{ margin: '6px 0 0' }}>{d.detail}</p>
    </div>
  )
}

// Element 3 — next action (Setup-guide current step; same graph-held state
// the Settings Setup guide renders — DE2E-6). Active flows get ONE calm CTA
// into the Setup guide; done/collapsed collapses to a status; degraded is
// honest (never a false next step).
function OverviewNextActionCard({ state, loading, onOpenSettings }) {
  const g = setupGuide(state)
  const a = overviewNextAction(g)
  if (!state && !loading) {
    return (
      <div className="card overview-element" aria-label="Next action">
        <div className="card-val">—</div>
        <div className="card-label">Next action</div>
        <p className="overview-detail dim small" style={{ margin: '6px 0 0' }}>Couldn't load setup status — refresh to retry.</p>
      </div>
    )
  }
  if (a.kind === 'loading') return <OverviewElementSkeleton label="Next action" />
  return (
    <div className="card overview-element" aria-label="Next action">
      <div className="card-val" style={{ fontSize: 20, color: (a.kind === 'active' || a.kind === 'done') ? 'var(--green,#4ade80)' : undefined }}>{a.value}</div>
      <div className="card-label">Next action</div>
      {a.kind === 'active' && (
        <div style={{ marginTop: 8 }}>
          <button type="button" className="btn-primary small" onClick={onOpenSettings}>Open Setup guide →</button>
        </div>
      )}
      {a.detail && <p className="overview-detail dim small" style={{ margin: '6px 0 0' }}>{a.detail}</p>}
    </div>
  )
}

// ── #3376: ONE shared 30s clock for every relative-time label ─────────────
// The Graphs Last-backup column used to own a `setInterval(30_000)` PER ROW
// (#1894 pattern): N graphs → N timers AND N independent leaf re-renders per
// tick, with a second copy of the same interval in MemorySources. This
// module-level store starts ONE interval when the first consumer subscribes
// and clears it when the last unsubscribes — every consumer re-renders on the
// same tick. `useSyncExternalStore` needs a referentially stable snapshot, so
// the cached epoch-ms value only changes inside the interval callback; the
// server snapshot mirrors it (no SSR clock skew).
const NOW_TICK_MS = 30_000
let nowTickValue = Date.now()
let nowTickTimer = null
const nowTickSubscribers = new Set()
function subscribeNowTick(cb) {
  nowTickSubscribers.add(cb)
  if (nowTickTimer === null) {
    nowTickTimer = setInterval(() => {
      nowTickValue = Date.now()
      for (const fn of nowTickSubscribers) fn()
    }, NOW_TICK_MS)
  }
  return () => {
    nowTickSubscribers.delete(cb)
    if (nowTickSubscribers.size === 0 && nowTickTimer !== null) {
      clearInterval(nowTickTimer)
      nowTickTimer = null
    }
  }
}
const getNowTick = () => nowTickValue
function useNowTick() {
  return React.useSyncExternalStore(subscribeNowTick, getNowTick, getNowTick)
}

// #3376 (2): the shared LOADING FLOOR latch. ONE implementation and ONE
// constant (BACKUP_LOADING_FLOOR_MS) so the Graphs Last-backup column and the
// API-Keys BackupsCard resolve on the same window — a hung /v1/backups used to
// show the card's `—` at 15s while the column stayed `…` forever. Returns true
// once `active` has been continuously true for `ms`; resets when it is not.
function useLoadingFloor(active, ms = BACKUP_LOADING_FLOOR_MS) {
  const [reached, setReached] = React.useState(false)
  React.useEffect(() => {
    if (!active) { setReached(false); return undefined }
    const t = setTimeout(() => setReached(true), ms)
    return () => clearTimeout(t)
  }, [active, ms])
  return reached
}

// #2000 (W4) review P2-6: the Backups summary relocated from the Overview to
// the API Keys tab. It needs its OWN loading floor — the old Overview card's
// frameStale latch only ticks while the Overview tab is mounted (#1842/#1923),
// so the relocated card can never rely on it. The floor is now SHARED with the
// Graphs Last-backup column (#3376) so the two backups surfaces cannot
// disagree: skeleton for BACKUP_LOADING_FLOOR_MS, then the honest '—' frame.
function BackupsCard({ status, count }) {
  const stale = useLoadingFloor(status === 'loading')
  const value = status === 'ok' ? (count || 'none')
    : (status === 'loading' && !stale) ? <span className="skeleton" style={SKEL_VALUE} aria-hidden="true" />
      : '—'
  return (
    <div className="card backups-card">
      <div className="card-val">{value}</div>
      <div className="card-label">Backups{status === 'error' ? ' — could not load (retry later)' : ''}</div>
    </div>
  )
}

// #2000 (W4): the Settings tab — the 7th tab (R2-11), FOUR homes (epic plan
// P3): Setup guide (DE2E-6 — same graph-held state the Overview next-action
// mirrors), GitHub connect, Memory sources (the ONLY live home of the four
// source toggles — DE2E-2 reachability), Captured sessions (DE2E-11 home).
// Single-owner (R2-10): W6 consumes the capture home (view/delete + DELETE
// /v1/sessions/{id}); W9 consumes the Setup-guide home (fork-aware resume
// #2000 (W4) + #17585 (D19 Option A): Settings uses a left-sidebar layout
// (Integrations, Billing & Usage, General & Policies, Security & Audit),
// collapsing to a horizontal scrollable pill bar at mobile widths.
// Integrations scales past 8+ connections via compact single-line rows +
// search/status filter + a prominent `+ Connect data source` searchable picker.
// Direct file uploads and captured sessions live under Knowledge → Sources.
function handleTablistKeyDown(e, items, currentIndex, onSelect) {
  if (!Array.isArray(items) || items.length === 0) return
  let nextIdx = -1
  if (e.key === 'ArrowRight' || e.key === 'ArrowDown') {
    nextIdx = (currentIndex + 1) % items.length
  } else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') {
    nextIdx = (currentIndex - 1 + items.length) % items.length
  } else if (e.key === 'Home') {
    nextIdx = 0
  } else if (e.key === 'End') {
    nextIdx = items.length - 1
  }
  if (nextIdx < 0 || nextIdx === currentIndex) return
  e.preventDefault()
  const nextItem = items[nextIdx]
  if (nextItem) onSelect(nextItem)
  const container = e.currentTarget?.parentElement
  const nextTab = container?.querySelectorAll?.('[role="tab"]')?.[nextIdx]
  if (nextTab && typeof nextTab.focus === 'function') {
    nextTab.focus()
  }
}

function SettingsTab(props) {
  const {
    section = 'integrations',
    onSelectSection = () => {},
    state, loading, onResumeSetup,
    github, githubConnected, reposCount, onConnectGithub, githubError,
    githubDisconnect, onOpenGithubDisconnect, onCloseGithubDisconnect, onConfirmGithubDisconnect,
    githubDisconnectDialogRef,
    sessions, sessionsOn, sessionsLoaded = false,
    memorySourcesProps,
    graphs, packs, hostedConnectors,
    billingContent = null,
    dashboardKeyLoginNode = null,
    team = null,
    currentOrgName = '',
    isOwner = false,
    onOpenKnowledgeSources = null,
    onOpenAccessActivity = null,
    onOpenConnectedAgents = null,
    onOpenExportOrg = null,
    requestedGithubSeq = 0,
    onGithubPanelRendered = null,
    onConsumeGithubSeq = null,
  } = props
  const [connectModalOpen, setConnectModalOpen] = React.useState(false)
  const [activeConfigPanel, setActiveConfigPanel] = React.useState(() => (requestedGithubSeq > 0 ? 'github' : null))
  const [sessionsConfigureSeq, setSessionsConfigureSeq] = React.useState(0)
  const sessionsConfigureCounterRef = React.useRef(0)
  const [githubFocusSeq, setGithubFocusSeq] = React.useState(0)
  const githubFocusCounterRef = React.useRef(0)
  const [hostedCatalogRows, setHostedCatalogRows] = React.useState([])
  const [openHostedSource, setOpenHostedSource] = React.useState(null)
  const [openHostedSeq, setOpenHostedSeq] = React.useState(0)
  const connectRestoreFnRef = React.useRef(null)
  const githubReturnElRef = React.useRef(null)
  const hostedTriggerElRef = React.useRef(null)
  const handledGithubSeqRef = React.useRef(requestedGithubSeq > 0 ? requestedGithubSeq : 0)
  const githubReqSeq = requestedGithubSeq || 0
  const settingsTabSection = section || 'integrations'
  const githubPanelRenderedRef = React.useRef(onGithubPanelRendered)
  githubPanelRenderedRef.current = onGithubPanelRendered
  const consumeGithubSeqRef = React.useRef(onConsumeGithubSeq)
  consumeGithubSeqRef.current = onConsumeGithubSeq

  React.useEffect(() => {
    if (!githubReqSeq) return
    if (githubReqSeq !== handledGithubSeqRef.current) {
      handledGithubSeqRef.current = githubReqSeq
      setActiveConfigPanel('github')
    }
    consumeGithubSeqRef.current?.(githubReqSeq)
  }, [githubReqSeq])

  const githubCardUnavailable = !loading && !state && !githubDisconnect.open && !githubDisconnect.result
  const githubCardVisible = activeConfigPanel === 'github' || Boolean(githubDisconnect.open || githubDisconnect.result)

  const prevGithubCardVisibleRef = React.useRef(githubCardVisible)
  React.useEffect(() => {
    const wasVisible = prevGithubCardVisibleRef.current
    prevGithubCardVisibleRef.current = githubCardVisible
    if (
      wasVisible
      && !githubCardVisible
      && settingsTabSection === 'integrations'
      && typeof document !== 'undefined'
      && (!document.activeElement || document.activeElement === document.body)
      && !hasActiveInertModal()
    ) {
      const fallbackEl = document.querySelector('[data-integration-row="github"] button')
        || document.getElementById('settings-memory-heading')
      if (fallbackEl && typeof fallbackEl.focus === 'function') {
        fallbackEl.focus()
      }
    }
  }, [settingsTabSection, githubCardVisible])

  React.useEffect(() => {
    if (
      settingsTabSection === 'integrations'
      && activeConfigPanel === 'github'
      && typeof githubPanelRenderedRef.current === 'function'
    ) {
      githubPanelRenderedRef.current()
    }
  }, [settingsTabSection, activeConfigPanel, githubCardUnavailable])

  const prevGithubUnavailableRef = React.useRef(githubCardUnavailable)
  React.useEffect(() => {
    const wasUnavailable = prevGithubUnavailableRef.current
    prevGithubUnavailableRef.current = githubCardUnavailable
    if (
      wasUnavailable
      && !githubCardUnavailable
      && settingsTabSection === 'integrations'
      && activeConfigPanel === 'github'
    ) {
      const heading = document.getElementById('settings-github-heading')
      if (heading && typeof heading.focus === 'function' && (!document.activeElement || document.activeElement === document.body)) {
        heading.focus()
      }
    }
  }, [settingsTabSection, activeConfigPanel, githubCardUnavailable])

  React.useEffect(() => {
    if (settingsTabSection !== 'integrations') {
      setSessionsConfigureSeq(0)
      setGithubFocusSeq(0)
      setConnectModalOpen(false)
      connectRestoreFnRef.current = null
      setOpenHostedSource(null)
      hostedTriggerElRef.current = null
      setHostedCatalogRows([])
    }
  }, [settingsTabSection])

  React.useEffect(() => {
    if (settingsTabSection !== 'integrations' || activeConfigPanel !== 'github' || !githubFocusSeq) return
    const heading = document.getElementById('settings-github-heading')
      || document.getElementById('settings-github-unavailable-heading')
    if (!heading) return
    if (typeof heading.scrollIntoView === 'function') {
      heading.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
    }
    if (typeof heading.focus === 'function') {
      heading.focus()
    }
    setGithubFocusSeq((cur) => (cur === githubFocusSeq ? 0 : cur))
  }, [settingsTabSection, activeConfigPanel, githubFocusSeq])

  const hostedOrgId = hostedConnectors?.orgId || ''
  React.useEffect(() => {
    setHostedCatalogRows([])
  }, [hostedOrgId])

  const pickerDemandSession = memorySourcesProps?.demandSession || null
  const pickerDemandOrg = typeof memorySourcesProps?.demandOrgId === 'string'
    ? memorySourcesProps.demandOrgId.trim()
    : ''
  const pickerDemandMember = typeof memorySourcesProps?.demandMemberId === 'string'
    ? memorySourcesProps.demandMemberId.trim()
    : ''
  const [, bumpPickerDemand] = React.useReducer((n) => n + 1, 0)
  React.useEffect(() => {
    if (!pickerDemandSession || typeof pickerDemandSession.subscribe !== 'function') return undefined
    return pickerDemandSession.subscribe(() => bumpPickerDemand())
  }, [pickerDemandSession])
  const pickerInterestStates = {}
  if (pickerDemandSession && pickerDemandOrg) {
    for (const tile of comingSoonTiles()) {
      pickerInterestStates[tile.key] = demandInterestState(
        pickerDemandSession,
        pickerDemandOrg,
        tile.key,
        pickerDemandMember,
      )
    }
  }

  const settingsReposCount = displayedReposCount({
    reposLoaded: reposCount != null,
    reposLoadFailed: false,
    reposListLength: reposCount,
    statusReposCount: github.repos,
  })
  const reposNote = githubConnected
    ? (settingsReposCount != null
      ? `${settingsReposCount} repo${settingsReposCount === 1 ? '' : 's'} available`
      : 'repos available')
    : null
  const issuesOn = issuesSourceOn(state || {}, Boolean(memorySourcesProps?.issuesWantOn))
  const docsOn = docsSourceOn(state || {}, Boolean(memorySourcesProps?.docsWantOn))
  const extractOn = state ? state.capture_extract !== false : true

  const compactRows = buildCompactIntegrationRows({
    githubConnected: state ? Boolean(githubConnected) : null,
    issuesOn,
    docsOn,
    reposCount: settingsReposCount,
    sessionsOn,
    sessionsLoading: loading,
    extractOn,
    sessionsCount: sessionsLoaded && Array.isArray(sessions) ? sessions.length : null,
    hostedConnectors: hostedCatalogRows,
  })

  const closeConnectModal = (opts) => {
    setConnectModalOpen(false)
    const shouldRestore = !opts || opts.restoreFocus !== false
    const fn = connectRestoreFnRef.current
    connectRestoreFnRef.current = null
    if (shouldRestore && typeof fn === 'function') {
      fn()
    }
  }

  const handleConfigureRow = (row, triggerEl = null) => {
    if (!row) return
    if (row.id === 'github') {
      const candidate = (triggerEl && typeof triggerEl.focus === 'function')
        ? triggerEl
        : (typeof document !== 'undefined' && document.activeElement && document.activeElement !== document.body
          ? document.activeElement
          : (typeof document !== 'undefined' ? document.querySelector('[data-integration-row="github"] button') : null))
      githubReturnElRef.current = candidate
      setActiveConfigPanel('github')
      githubFocusCounterRef.current += 1
      setGithubFocusSeq(githubFocusCounterRef.current)
      return
    }
    if (row.id === 'agent_sessions') {
      setActiveConfigPanel('sessions')
      sessionsConfigureCounterRef.current += 1
      setSessionsConfigureSeq(sessionsConfigureCounterRef.current)
      return
    }
    if (row.sourceType) {
      const candidate = (triggerEl && typeof triggerEl.focus === 'function')
        ? triggerEl
        : (typeof document !== 'undefined' && document.activeElement && document.activeElement !== document.body
          ? document.activeElement
          : (typeof document !== 'undefined' ? document.querySelector(`[data-integration-row="${row.id}"] button`) : null))
      hostedTriggerElRef.current = candidate
      setOpenHostedSource(row.sourceType)
      setOpenHostedSeq((n) => n + 1)
    }
  }

  const closeGithubConfigPanel = () => {
    const returnEl = githubReturnElRef.current
    githubReturnElRef.current = null
    if (githubReqSeq > 0) consumeGithubSeqRef.current?.(githubReqSeq)
    if (returnEl && returnEl.isConnected && typeof returnEl.focus === 'function') {
      returnEl.focus()
    } else if (typeof document !== 'undefined') {
      const fallbackEl = document.querySelector('[data-integration-row="github"] button')
        || document.querySelector('[data-connect-data-source="true"]')
      if (fallbackEl && typeof fallbackEl.focus === 'function') {
        fallbackEl.focus()
      }
    }
    setActiveConfigPanel(null)
  }

  return (
    <section className="settings settings-shell" aria-label="Settings">
      <aside className="settings-sidebar" aria-label="Settings sections">
        <h2>Settings</h2>
        <nav className="settings-nav" role="tablist" aria-label="Settings categories" aria-orientation="vertical">
          {SETTINGS_SECTIONS.map((item, idx) => {
            const active = section === item.id
            return (
              <button
                key={item.id}
                type="button"
                role="tab"
                aria-selected={active}
                tabIndex={active ? 0 : -1}
                data-settings-section={item.id}
                className={`settings-nav-item${active ? ' active' : ''}`}
                onClick={() => onSelectSection(item.id)}
                onKeyDown={(e) => handleTablistKeyDown(e, SETTINGS_SECTIONS, idx, (next) => onSelectSection(next.id))}
              >
                {item.label}
              </button>
            )
          })}
        </nav>
      </aside>

      <div className="settings-content">
        {section === 'integrations' && (
          <div className="settings-panel" role="tabpanel" aria-label="Integrations">
            <section className="settings-home" aria-labelledby="settings-memory-heading">
              <h3 id="settings-memory-heading" tabIndex={-1}>Integrations</h3>
              <p className="dim small">
                Manage connected data sources for this Organization. Upload files and inspect captured sessions under Knowledge &rarr; Sources.
              </p>
              <p className="dim small" style={{ marginTop: 4 }}>
                Session recording is allowed by default unless you switch it off here, and machines still opt in separately before sending sessions (<code>{CAPTURE_OPT_IN_LINE}</code>; on Pi, installing the extension is the opt-in).
              </p>

              <CompactIntegrationsDirectory
                rows={compactRows}
                onConnectClick={(restoreFn) => {
                  connectRestoreFnRef.current = restoreFn
                  setConnectModalOpen(true)
                }}
                onConfigureRow={handleConfigureRow}
                onOpenSources={onOpenKnowledgeSources}
              />

              {/* Unified GitHub connection + disconnect card */}
              {githubCardVisible && (
                <div className="card" style={{ marginTop: 14 }}>
                  {activeConfigPanel === 'github' && (
                    <div className="row" style={{ marginBottom: 6, justifyContent: 'flex-end' }}>
                      <button type="button" className="ghost small" onClick={closeGithubConfigPanel}>
                        Done
                      </button>
                    </div>
                  )}
                  {githubCardUnavailable ? (
                    <section className="settings-home" aria-labelledby="settings-github-unavailable-heading">
                      <h3 id="settings-github-unavailable-heading" tabIndex={-1}>GitHub</h3>
                      <p className="error" role="alert">Couldn't load GitHub status — refresh to try again.</p>
                    </section>
                  ) : (
                  <section className="settings-home" aria-labelledby="settings-github-heading">
                    <h3 id="settings-github-heading" tabIndex={-1}>GitHub</h3>
                    {loading ? (
                      <p className="dim">Loading GitHub status…</p>
                    ) : githubConnected ? (
                      <p className="dim small">
                        <span className="live">Connected</span>{reposNote ? ` (${reposNote}). ` : '. '}
                        Choose which repositories to sync under Data sources below.
                      </p>
                    ) : (
                      <>
                        <p className="dim small">
                          Connect GitHub to bring issues, pull requests, and repository docs into your Organization.
                        </p>
                        <div style={{ marginTop: '0.5rem' }}>
                          <button type="button" className="btn-primary" onClick={onConnectGithub} disabled={github.busy} aria-busy={github.busy}>
                            {github.busy && <InlineSpinner />}
                            {github.busy ? 'Connecting…' : 'Connect GitHub'}
                          </button>
                        </div>
                        {githubError && <p className="error" role="alert" style={{ marginTop: '0.5rem' }}>{githubError}</p>}
                      </>
                    )}
                    <div style={{ marginTop: '0.5rem' }}>
                      <GithubDisconnectControl
                        connected={githubConnected}
                        open={githubDisconnect.open}
                        busy={githubDisconnect.busy}
                        error={githubDisconnect.error}
                        result={githubDisconnect.result}
                        onOpen={onOpenGithubDisconnect}
                        onClose={onCloseGithubDisconnect}
                        onConfirm={onConfirmGithubDisconnect}
                        dialogRef={githubDisconnectDialogRef}
                      />
                    </div>
                  </section>
                  )}
                </div>
              )}

              {/* Source controls & demand catalog — visible beneath the compact
                  connected directory for GitHub Issues/Docs modals, Agent session
                  recording switches, hosted connectors, and #15900 demand capture. */}
              <div className="settings-sources-body" style={{ marginTop: 18 }}>
                <MemorySources
                  {...memorySourcesProps}
                  stateUnavailable={!loading && !state}
                  requestedOpenTile={activeConfigPanel === 'sessions' ? 'sessions' : null}
                  requestedOpenSeq={sessionsConfigureSeq}
                  onRequestedOpenHandled={(seq) => {
                    setSessionsConfigureSeq((cur) => (cur === seq ? 0 : cur))
                  }}
                />
                {hostedConnectors && (() => {
                  const effectiveHostedSource = openHostedSource || hostedConnectors.initialOpenSource
                  const matchingHostedReturn = Boolean(
                    effectiveHostedSource && effectiveHostedSource === hostedConnectors.initialOpenSource,
                  )
                  return (
                    <HostedConnectorsPanel
                      key={hostedConnectors.orgId || 'org'}
                      graphs={graphs}
                      {...hostedConnectors}
                      deferModal={connectModalOpen || Boolean(hostedConnectors.deferModal)}
                      onCatalogChange={setHostedCatalogRows}
                      initialOpenSource={effectiveHostedSource}
                      initialOpenSeq={openHostedSeq}
                      initialReturnStatus={matchingHostedReturn ? hostedConnectors.initialReturnStatus : null}
                      initialReturnReason={matchingHostedReturn ? hostedConnectors.initialReturnReason : null}
                      initialOAuthPayload={matchingHostedReturn ? hostedConnectors.initialOAuthPayload : null}
                      initialTriggerRef={hostedTriggerElRef}
                      onClearReturn={() => {
                        hostedTriggerElRef.current = null
                        setOpenHostedSource(null)
                        hostedConnectors.onClearReturn?.()
                      }}
                    />
                  )
                })()}
              </div>
            </section>

            <ConnectDataSourceModal
              open={connectModalOpen}
              onClose={closeConnectModal}
              githubConnected={state ? Boolean(githubConnected) : null}
              hostedConnectors={hostedCatalogRows}
              interestStates={pickerInterestStates}
              onSelectGithub={() => handleConfigureRow(
                { id: 'github' },
                typeof document !== 'undefined' ? document.querySelector('[data-connect-data-source="true"]') : null,
              )}
              onSelectSessions={() => handleConfigureRow({ id: 'agent_sessions' })}
              onSelectUpload={() => onOpenKnowledgeSources?.()}
              onSelectHostedConnector={(srcType) => {
                hostedTriggerElRef.current = typeof document !== 'undefined'
                  ? document.querySelector('[data-connect-data-source="true"]')
                  : null
                setOpenHostedSource(srcType)
                setOpenHostedSeq((n) => n + 1)
              }}
              onSelectComingSoon={(tileKey) => {
                if (tileKey && memorySourcesProps?.demandSession && memorySourcesProps?.demandOrgId) {
                  void runDemandInterest({
                    session: memorySourcesProps.demandSession,
                    orgId: memorySourcesProps.demandOrgId,
                    memberId: memorySourcesProps.demandMemberId || '',
                    integrationKey: tileKey,
                    surface: DEMAND_SURFACE_SETTINGS,
                    recordDemandClick: memorySourcesProps.recordDemandClick,
                    loadDemandHistory: memorySourcesProps.loadDemandHistory,
                  })
                }
                closeConnectModal()
                setActiveConfigPanel('sessions')
              }}
            />
          </div>
        )}

        {section === 'billing' && (
          <div className="settings-panel" role="tabpanel" aria-label="Billing and Usage">
            {billingContent}
          </div>
        )}

        {section === 'general' && (
          <div className="settings-panel" role="tabpanel" aria-label="General and Policies">
            <section className="settings-home card" aria-label="Organization overview">
              <h3>Organization</h3>
              <p className="dim small">
                <strong>{currentOrgName || 'Your Organization'}</strong>
                {team?.tier ? ` · ${TIER_LABELS[team.tier] || team.tier} plan` : ''}
                {team?.org_id ? <> · <code>{team.org_id}</code></> : null}
              </p>
            </section>

            {dashboardKeyLoginNode}

            <section className="settings-home" aria-labelledby="settings-setup-guide-heading">
              <h3 id="settings-setup-guide-heading" tabIndex={-1}>Setup guide</h3>
              <p className="dim small">Where your Organization is in setup — Resume reopens the setup wizard and walks you through what&apos;s left. Your Organization is already saved.</p>
              <SetupGuideCard state={state} loading={loading} onResume={onResumeSetup} />
            </section>

            <section className="settings-home" aria-labelledby={PACK_SETTINGS_SECTION_ID}>
              <h3 id={PACK_SETTINGS_SECTION_ID} tabIndex={-1}>Configured packs</h3>
              <p className="dim small">
                Each graph draws its vocabulary from the packs configured here.{' '}
                <strong>Turn off</strong> — {PACK_CONSEQUENCE.disable} Changes apply to one graph only.
              </p>
              {selectorGraphs(graphs).length === 0 ? (
                packs.graphsStatus === 'error' ? (
                  <>
                    <p className="dim small" role="alert">
                      Couldn't load graphs — check your connection and try again.
                    </p>
                    <button type="button" className="btn-secondary" onClick={() => packs.onRetryGraphs()}>
                      Retry
                    </button>
                  </>
                ) : (
                  <p className="dim small">
                    {packs.graphsStatus === 'denied'
                      ? 'Graph list is only visible to members.'
                      : packs.graphsStatus === 'ok'
                        ? 'No graphs yet — create one under Graphs & Access, then configure its packs here.'
                        : 'Loading graphs…'}
                  </p>
                )
              ) : (
                <>
                  <div className="packs-home-controls">
                    <label htmlFor="packs-graph-select" className="dim small">Graph</label>
                    <select
                      id="packs-graph-select"
                      className="graph-recording-select"
                      aria-label="Graph whose packs to configure"
                      value={packs.graphId || ''}
                      onChange={(e) => packs.onSelectGraph(e.target.value)}
                    >
                      {selectorGraphs(graphs).map((g) => (
                        <option key={g.graph_id} value={g.graph_id}>
                          {graphLabel(g)}{g.kind === 'default' && graphLabel(g) !== g.graph_id ? ' (default)' : ''}
                        </option>
                      ))}
                    </select>
                    <button
                      type="button"
                      className="btn-primary"
                      disabled={!packs.graphId}
                      onClick={(e) => packs.onOpen(e.currentTarget)}
                    >
                      {packs.canManage ? 'Configure packs' : 'View packs'}
                    </button>
                  </div>
                  {packs.status === 'loading' ? (
                    <p className="dim small">Loading packs…</p>
                  ) : packs.status === 'error' ? (
                    <p className="error" role="alert">
                      {packs.error || 'Couldn\u2019t load this graph\u2019s packs.'}{' '}
                      <button type="button" className="ghost small" onClick={() => packs.onReload()}>Retry</button>
                    </p>
                  ) : packs.body ? (
                    <p className="dim small" aria-live="polite">{packCountLine(packs.body)}</p>
                  ) : null}
                  {!packs.canManage && (
                    <p className="dim small">Only owners and admins can change a graph’s packs.</p>
                  )}
                </>
              )}
            </section>
          </div>
        )}

        {section === 'security' && (
          <div className="settings-panel" role="tabpanel" aria-label="Security and Audit">
            <section className="settings-home card" aria-labelledby="settings-security-export-heading">
              <h3 id="settings-security-export-heading">Step-up Export Protection</h3>
              <p className="dim small">
                Exporting Organization or Graph data always requires owner authority, redacts secrets, writes an audit event, and enforces fresh sign-in verification.
              </p>
              <div style={{ marginTop: 10, display: 'flex', gap: 8, flexWrap: 'wrap' }}>
                {isOwner && typeof onOpenExportOrg === 'function' && (
                  <button type="button" className="small" onClick={onOpenExportOrg}>
                    Export Organization data
                  </button>
                )}
                {typeof onOpenAccessActivity === 'function' && (
                  <button type="button" className="ghost small" onClick={onOpenAccessActivity}>
                    Open Audit Log &amp; Effective Access →
                  </button>
                )}
                {typeof onOpenConnectedAgents === 'function' && (
                  <button type="button" className="ghost small" onClick={onOpenConnectedAgents}>
                    Manage my Connected Agents →
                  </button>
                )}
              </div>
            </section>
          </div>
        )}
      </div>
    </section>
  )
}

// Captured-session transcript rendering now lives in KnowledgeSourcesView.jsx
// (`Knowledge → Sources`, #17585 / D19 Option A).



// Non-secret claim-intent marker (parent domain): lets the welcome page's
// Phase-2 mint guard and the signin/signup claim-intent routing on
// tortoise.premiselabs.co know a claim is in flight from the dashboard
// (app.premiselabs.co) — without exposing the raw tt_ key (P1-2).
// Short TTL (1h — the OAuth round-trip is minutes); SameSite=Lax, Secure via
// the host-conditional secureAttr() (#1857) so the marker also works on
// localhost/previews.
function setClaimPendingMarker() {
  try {
    const expires = new Date(Date.now() + 60 * 60 * 1000).toUTCString()
    document.cookie = `${CLAIM_PENDING_COOKIE}=1${domainAttr()}; Path=/; SameSite=Lax${secureAttr()}; Expires=${expires}`
  } catch { /* best-effort */ }
}

function clearClaimPendingMarker() {
  try {
    document.cookie = `${CLAIM_PENDING_COOKIE}=;${domainAttr()}; Path=/; SameSite=Lax${secureAttr()}; Max-Age=0`
  } catch { /* best-effort */ }
}
// #3501/#4054: the legacy parent-domain session adapter is DELETED — the
// JS-readable cross-subdomain session cookie, the supabase-js client it fed,
// and the window-global bridge factory it mirrored. For the BFF session the
// browser holds exactly one credential (the HttpOnly `__Host-session` cookie)
// and every read and action rides the same-origin BFF. The host-conditional
// attributes below survive for the NON-SECRET claim-intent marker
// (`tt_claim_pending`).
const COOKIE_DOMAIN = '.premiselabs.co'
// #1857: host-conditional cookie attributes (RFC 6265). A hardcoded
// `Domain=.premiselabs.co; Secure` is REJECTED by the browser on localhost,
// 127.0.0.1, and *.pages.dev preview origins (non-matching Domain → cookie
// silently dropped; Secure over http → dropped) → getSession() null → bounce
// to /auth on every load. Mirrors the host-conditional helpers in
// tortoise/oauth.py — the shared website/assets/supabase-session.js bridge was
// DELETED in #3559, so oauth.py is now the only sibling (and this is a MARKER
// writer, not a session adapter: tests/test_cross_subdomain_cookie_sync.py
// pins the helper parity).
const isLocal = () => {
  const h = window.location.hostname
  if (h === 'localhost' || h === '127.0.0.1' || h === '::1' || h === '[::1]') return true
  if (h.startsWith('10.') || h.startsWith('192.168.')) return true
  return /^172\.(1[6-9]|2\d|3[01])\./.test(h)
}
const isPremiselabsHost = () => {
  const h = window.location.hostname
  return h === 'premiselabs.co' || h.endsWith('.premiselabs.co')
}
// Domain attribute only on premiselabs.co hosts — host-only cookie elsewhere
// (localhost, *.pages.dev previews) so those origins keep working.
const domainAttr = () => (isPremiselabsHost() && !isLocal() ? '; Domain=' + COOKIE_DOMAIN : '')
// Secure only on non-local origins — localhost/loopback/RFC1918 http would
// reject a Secure cookie.
const secureAttr = () => (isLocal() ? '' : '; Secure')

// #4054: the session bridge used to inject a global origin-aware bounce (a hop
// to tortoise.premiselabs.co/auth). The BFF moved auth onto THIS origin, so the
// bounce is now a plain same-origin navigate — and the global dies with the
// bridge.
//
// Back-proof by construction: `location.replace` overwrites the history entry
// instead of pushing one, so Back cannot land on the signed-out page and
// re-trigger the bounce. `search` carries the #1224 OAuth error banner; `hash`
// carries the #1909 denied-provider fragment. A live token fragment must NEVER
// be forwarded from here — under the BFF no fragment carries a credential, and
// forwarding one would reintroduce the #1566 drop/loop.
function bounceToAuth(search = "", hash = "") {
  // #3930: carry the requested pathname (+ query) as /auth's `next`, so a
  // signed-out deep link returns to the page asked for. Path-only, same-origin
  // by construction — `authBounceTarget` reads this document's own pathname and
  // the /auth page re-validates it against the mirrored allowlist.
  window.location.replace(
    authBounceTarget({ pathname: window.location.pathname, search, errorHash: hash }),
  )
}


// #1909: supabase-js implicit flow returns OAuth error params in the URL
// FRAGMENT (#error=…&error_code=…) — not just the search string (a denied
// claim OAuth round-trip returns as ?claim=1#error=… on this origin). The
// client consumes the fragment during init, so snapshot it FIRST (mirrors
// welcome.html's landingHash) and read error params from BOTH surfaces.
const landingHash = window.location.hash
// #2509 / #17585: canonical 4 top-level tabs + Profile (+ legacy hashes mapped
// cleanly via dashboardNav.js).
const KNOWN_TABS = ['overview', 'map', 'access', 'settings', 'profile']
const SETUP_HASH = '#/setup'
function oauthErrorParams() {
  const p = new URLSearchParams(window.location.search)
  const h = new URLSearchParams(landingHash.replace(/^#/, ''))
  const get = (k) => p.get(k) || h.get(k) || ''
  return { error: get('error'), error_code: get('error_code'), error_description: get('error_description') }
}
// #1909: the /auth bounce may carry an OAuth error FRAGMENT (#error=…).
// Forward it to /auth ONLY when it holds error params — a live token
// fragment (access_token / refresh_token / code) must never be re-ingested
// by the destination (the #1566 invariant).
function oauthErrorHash() {
  if (!landingHash) return ''
  if (/[?&#](?:access_token|refresh_token|code)=/.test(landingHash)) return ''
  return /[?&#](?:error|error_code|error_description)=/.test(landingHash) ? landingHash : ''
}

// #3501/#4054: there is NO client-side supabase-js client any more. For the BFF
// session the browser holds no client session, so `window.supabase` is never
// consulted: every session read is `/api/session` and every auth ACTION is a
// same-origin BFF route (`/auth/*`). A CDN/vendor load failure can therefore no
// longer gate the dashboard, and there is no client storage adapter to drift out
// of sync.

// #1719 (Task 6): humanize an API error detail body. Server failures carry
// dict details ({"error_code": ..., "message": ...}) — render the message,
// never raw JSON (JSON.stringify of the dict). 5xx → the unified
// unavailable copy (contract with signup.html + hosted_api's
// _control_plane_unavailable()).
const UNAVAILABLE_COPY = 'Sign-in is temporarily unavailable — try again in a moment.'
function apiErrorText(status, b) {
  // #1738: a server-provided STRING detail wins BEFORE the >=500 blanket —
  // /v1/signup/email returns the signup-flavored "Signup service temporarily
  // unavailable — try again in a moment." on 5xx, so a signup failure shows
  // signup copy while sign-in surfaces keep the unified copy (503 dict
  // details → message field, or no detail → blanket below, unchanged).
  if (b && b.detail && typeof b.detail === 'string') return b.detail
  if (status >= 500) return UNAVAILABLE_COPY
  if (b && b.detail) {
    const d = b.detail
    if (typeof d === 'object' && d !== null) {
      if (typeof d.message === 'string' && d.message) return d.message
      return JSON.stringify(d)
    }
  }
  return null
}

// #1841: skeleton shimmer slots for the overview cards — one shared inline
// style per slot size (value ≈ number height, label ≈ 13px caption). Spans
// carry aria-hidden in JSX; the visible progress lives in the role=status cue.
// #1842 P2-2 (CLS): heights are 1.2em/1.2em so the skeleton BOX matches the
// real line box exactly — .card-val line-height 1.2 × 28px = 33.6px and
// .card-label line-height 1.2 × 13px = 15.6px (the old 1.4em/0.9em rendered
// 39.2px/11.7px, so each skeleton→text swap jittered the card height).
const SKEL_VALUE = { width: '60%', height: '1.2em' }
const SKEL_LABEL = { width: '45%', height: '1.2em' }

// #2755: the prompt card is a PLAIN REGION with exactly ONE explicit copy
// control. The #2698 build wrapped the whole card in a `role="button"`
// container holding two real `<button>`s — an interactive element nested in an
// interactive element (WCAG 4.1.2 / 1.3.1: an AT announces a button containing
// buttons, and the container's aria-label competed with the children's names),
// and because the container was the click target, a drag-select inside the card
// fired a copy on mouse-up and silently overwrote the user's clipboard.
//
// Chosen resolution (issue's option b): demote the container, keep one
// control. Rationale: (a) it satisfies BOTH required conditions outright —
// nothing interactive is nested (the single button is the only control) and
// there is no container click handler left to fire on a drag-select, so no
// selection guard is needed; (b) it removes a duplicate tab stop and the
// competing accessible names the three-way design created; (c) the surviving
// control is the primary bottom button (largest target, matches the Copy
// button convention used by the build fork and the key rows). The three-way
// intent is deliberately NOT preserved: keeping "click anywhere copies" would
// require the container to stay a control, which is the violation itself.
// #2935: a copy control must not claim a success it did not have. `writeText`
// returns a promise that REJECTS asynchronously on a refused write (clipboard
// permission denied, non-secure context, no user activation). A synchronous
// `try { writeText() } catch {}` never sees that rejection — it catches only a
// *missing* clipboard — so every such site flipped its label to 'Copied ✓'
// (and announced it through the live region) while the clipboard still held the
// previous contents. Resolve the write, then decide.
async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text)
    return true
  } catch {
    return false
  }
}

// #2935: the inline copy buttons carry their outcome in their own label, so a
// refused write must not read as a success. `label` is the button's resting
// text, restored after the flash.
async function copyInline(e, text, label) {
  const btn = e.currentTarget
  const ok = await copyText(text)
  const shown = ok ? 'Copied' : 'Copy failed'
  btn.textContent = shown
  // #2935 (review 3): conditional, so a stale timer cannot erase a LATER state
  // on the same button. (Round 2 fixed this direction only for the failure
  // timer; the success timer had the identical shape.)
  setTimeout(() => { if (btn.textContent === shown) btn.textContent = label }, ok ? 1600 : 4000)
}

// #2935 (review P2): the sentinel a copy control renders as a failure. Shared
// so the setter and the label render cannot drift apart.
const COPY_FAILED = '__copy_failed__'
// #2935 (review P2): the failure marker is keyed to the PAYLOAD it belongs to.
// One bare App-level sentinel relabelled EVERY step row "Copy failed" — rows
// whose payload was never attempted — and carried that onto the next harness.
const copyFailedKey = (text) => `${COPY_FAILED}|${text}`

function WizardPromptCard({ text, label, region, onCopied }) {
  const [copied, setCopied] = React.useState(false)
  const [copyFailed, setCopyFailed] = React.useState(false)
  // #2935 (review 4): the success flash timer must be CANCELLED, not merely
  // value-guarded — `copied` is a boolean, so it cannot tell two successes
  // apart, and this card is reconciled in place across a prompt change, so a
  // pending timer from prompt A would fire and truncate prompt B's own flash.
  const copyTimerRef = React.useRef(null)
  // #2935 (review P2): the card is reconciled IN PLACE across harness switches
  // (it renders inside a stable WizardBlock with no `key`), so a refusal on one
  // prompt left 'Copy failed' on the NEXT one — a payload never attempted, the
  // mirror of the defect this PR fixes. `copied` had the same latent staleness.
  React.useLayoutEffect(() => {
    setCopied(false)
    setCopyFailed(false)
    return () => clearTimeout(copyTimerRef.current)
  }, [text])
  // #2912 (PR-gate a11y): the scroll region must have a UNIQUE accessible name
  // per card — the 2-card surfaces (Pi, Cursor) render two `role="region"`
  // landmarks, and a shared "Setup prompt" name made them
  // indistinguishable to a screen-reader user navigating by landmark
  // (axe `landmark-unique`). Derive it from the button's own label, which is
  // already per-card ("Copy step 1 prompt" → "step 1 prompt").
  // #3218: the labels no longer carry their own numbering — the numbered
  // circles above them own the order, so the button/region names describe the
  // PROMPT instead ("Copy the connect prompt" → "the connect prompt").
  //
  // ⛔ #14907 wave 3 (review cycle 2, P2): `label` alone is no longer unique.
  // Multi-select renders `renderHarnessGroup(leaf)` once per ticked harness, and
  // `WIZARD_CAPTIONS.connectLabel`/`verifyLabel` are leaf-INDEPENDENT
  // (`wizardPrompts.js`), so two 2-block harnesses ticked put two
  // `<pre role="region" aria-label="the connect prompt">` in the document — the
  // exact `landmark-unique` failure #2912 derived this name to prevent, one
  // surface over. `region` is the harness's display name, passed by the group
  // renderer, which makes the name unique per CARD ("the connect prompt for
  // Claude Code"). Cards outside a group pass no `region` and keep their own
  // names unchanged.
  const regionLabel = (label ? label.replace(/^Copy\s+/i, '') : 'Setup prompt')
    + (region ? ` for ${region}` : '')
  const doCopy = React.useCallback(async () => {
    // #2935: `copied` drives both the 'Copied ✓' label and the live region, so
    // it is set only from a resolved write. On a refused write the prompt stays
    // on screen and the alert below names the real fallback.
    if (!(await copyText(text))) {
      setCopied(false)
      setCopyFailed(true)
      return
    }
    setCopyFailed(false)
    setCopied(true)
    clearTimeout(copyTimerRef.current)
    copyTimerRef.current = setTimeout(() => setCopied(false), 1600)
    // #2936: the card REPORTS a resolved write; the surface that knows what the
    // copy MEANS decides whether it is attributed (main.jsx `wizardBeacon`).
    // Only on success — the analytics must never count a copy the user could
    // not paste (#2935).
    if (onCopied) onCopied()
  }, [text, onCopied])
  return (
    <div className="wizard-prompt-card">
      {/* #2912 (review cycle 2): the long prompts scroll, so the <pre> is a
          scroll REGION — it must be reachable by keyboard (WCAG 2.1.1 /
          axe `scrollable-region-focusable`). The copy control stays OUTSIDE
          the scroll container so it never scrolls away. */}
      <pre className="wizard-prompt-text" tabIndex={0} role="region" aria-label={regionLabel}>{text}</pre>
      {/* #2827 (round-2 P2): the button's own label flips to 'Copied ✓' for
          1.6s — a sighted-only signal. This live region announces the copy
          outcome to screen readers. */}
      <span className="sr-only" role="status" aria-live="polite">{copied ? 'Copied to clipboard' : ''}</span>
      <div className="wizard-prompt-actions">
        <button type="button" className={copied ? 'ghost small' : 'btn-primary small'}
          onClick={doCopy}>
          {copied ? 'Copied ✓' : (copyFailed ? 'Copy failed' : (label || 'Copy'))}
        </button>
      </div>
      {copyFailed && (
        <p className="error small" role="alert" style={{ marginTop: 8 }}>
          Your browser blocked the clipboard — select the text above and press ⌘/Ctrl-C.
        </p>
      )}
    </div>
  )
}

// #3218: ONE statement of when the connect-step plaintext stops being visible
// and how to get another one — shared by the shared key row, the Codex Desktop
// block and the build-fork SDK block so the three surfaces cannot drift. NOT
// "shown once": the plaintext is React state that stays visible for the whole
// connect step (a Back/Continue round trip keeps it), is never persisted to
// localStorage, and is dropped by wizardComplete, any wizard exit, or the key
// row's revoke/rotate.
const KEY_VISIBILITY_NOTE = `Visible only while you're on this step. Save it in your password manager (like 1Password) now, because we can't show it again after you leave setup. You can create another key from the API Keys page; rotating replaces this key, so your agent would need the new one.`

// #2912: one numbered block of the connect step ("1 Get your API key" →
// "2 Set up Claude Code"). Before this the step was a flat run of captions,
// cards and buttons with ad-hoc margins, so nothing communicated ORDER.
// The block owns its own spacing + rule; the step body just stacks blocks.
function WizardBlock({ step, title, children }) {
  return (
    <section className="wizard-block">
      {/* #3218 (a11y): the ordinal badge is aria-hidden (it is decoration for
          sighted users), so the ordering has to reach assistive tech another
          way — the heading's accessible name carries it. */}
      <h2 className="wizard-block-title" aria-label={step != null ? `Step ${step}: ${title}` : undefined}>
        {step != null && <span className="wizard-block-step" aria-hidden="true">{step}</span>}
        {title}
      </h2>
      <div className="wizard-block-body">{children}</div>
    </section>
  )
}

// #4335: the checkout CTA for the billing surfaces in this issue's scope
// (Billing plan cards, welcome plan chooser, API-keys cap notice). A missing
// server price id renders a DISABLED Upgrade control + the honest reason; it
// never becomes a marketing link. The caller may add the secondary
// "Compare plans" link. Other CTAs keep their own controls: the header badge
// (#4331) and the error banner (#4639's nudgeRoute gate, which is unreachable
// without a server price id).
// #4386: the Graphs-tab lock line reads this control too, with its own copy.
function UpgradeCta({ priceId, onUpgrade, pending, className = 'ghost', block = false, anyConfigured = false, label = 'Upgrade' }) {
  const reasonId = React.useId()
  const cta = checkoutCtaFor(priceId, { anyConfigured, label })
  if (cta.disabled) {
    // #4335 review: native `disabled` already conveys the state (a redundant
    // aria-disabled would contradict it), and the reason is visible AND tied
    // to the control via aria-describedby. The wrapper stacks button-over-
    // reason so a two-element fragment cannot wedge the reason between the
    // controls of a single-row flex container (.cap-notice). `block` makes the
    // disabled button fill a .plan-card exactly like the enabled one (which is
    // a stretched direct child); the cap-notice stays content-width.
    return (
      <span style={{ display: 'inline-flex', flexDirection: 'column', alignItems: block ? 'stretch' : 'flex-start', gap: 4, width: block ? '100%' : undefined }}>
        <button className={className} disabled title={cta.reason} aria-describedby={reasonId}>
          {cta.label}
        </button>
        <span id={reasonId} className="dim small" style={{ textAlign: 'left' }}>{cta.reason}</span>
      </span>
    )
  }
  return (
    <button className={className} onClick={onUpgrade} disabled={pending}>
      {pending ? 'Opening checkout…' : cta.label}
    </button>
  )
}

// #4330: ONE cap notice, TWO surfaces — the API Keys tab and the create-key
// modal. Extracted so the upgrade CTA cannot drift between them; the modal MUST
// carry it. Before this, a create-key 402 advanced the modal to a broken 'done'
// stage (an empty `.key-value` box, and a clipboard write of the literal
// "null") while the notice sat on the tab BEHIND the modal, invisible.
function CapNotice({ text, team, route, checkoutPending, billingPending, onUpgrade, onManage }) {
  // A cap-notice "Upgrade" must be a REAL upgrade: the next configured paid
  // tier strictly above the org's current tier. When a higher tier exists but
  // the catalog is entirely down, show the honest DISABLED control (never the
  // marketing link as the substitute CTA); when the deployment sells no higher
  // tier, render no CTA at all — never a current/downgrade plan.
  // #4639: a PAYING team gets the portal instead (checkout 409s on an active
  // subscription), so `route` decides which control renders.
  const { target, outage } = capNoticeUpgrade(team, planOptions().map((p) => p.tier))
  return (
    <div className="cap-notice" style={{ display: 'flex', gap: '0.75rem', alignItems: 'center', margin: '0.5rem 0 1rem', padding: '0.6rem 0.85rem', border: '1px solid var(--border, #d0d7de)', borderRadius: 8, background: 'var(--bg-soft, #f6f8fa)' }}>
      <span className="dim small">{text}</span>
      {/* #4335: never a marketing link as the CTA — a real checkout control
          when a higher tier is offered, an honest DISABLED control during a
          catalog outage, and nothing when the deployment sells no higher tier.
          #4639: a PAYING team gets the portal instead (checkout 409s on an
          active subscription), so `route` decides which control renders. */}
      {route === 'portal' ? (
        <button className="ghost small" onClick={onManage} disabled={billingPending}>
          {billingPending ? 'Opening portal…' : 'Manage subscription'}
        </button>
      ) : target ? (
        <UpgradeCta priceId={target.priceId} onUpgrade={() => onUpgrade(target.priceId)} pending={checkoutPending} className="ghost small" />
      ) : outage ? (
        <UpgradeCta priceId="" onUpgrade={onUpgrade} pending={checkoutPending} className="ghost small" />
      ) : null}
      <a className="ghost small" href={COMPARE_PLANS_URL} target="_blank" rel="noreferrer">Compare plans</a>
    </div>
  )
}

// #4335: whether the cap-notice copy's "or upgrade to add more" is truthful
// for this org (a real offered upgrade, or one temporarily unavailable due to
// a catalog outage) — false for the top tier or a deployment selling no higher
// tier.
function teamHasUpgrade(team) {
  return capNoticeUpgrade(team, planOptions().map((p) => p.tier)).hasUpgrade
}

function App() {
  // A different account needs a fresh dashboard, even in the same Organization.
  // Remount to discard the old setup, its keys and any pending UI updates.
  const [sessionVersion, onAccountChange] = React.useReducer(version => version + 1, 0)
  // Only the initial load needs the fragment captured before OAuth cleanup.
  // A new account starts at the address the user is looking at now.
  // Prefer the CURRENT hash when it has already advanced before mount (a
  // hash navigation can land between bundle evaluation and the first render);
  // fall back to landingHash only if OAuth cleanup has emptied it.
  const initialHash = sessionVersion === 0
    ? (window.location.hash || landingHash)
    : window.location.hash
  return <Dashboard key={sessionVersion} initialHash={initialHash} onAccountChange={onAccountChange} />
}

function Dashboard({ initialHash, onAccountChange }) {
  // #1280 (P0, mirrored from fix/1280): banner state MUST live inside the
  // component — a module-top-level useState crashes the whole bundle.
  const [banner, setBanner] = React.useState('')
  const { navRef, fading: navFadesRight } = useNavOverflowFade()
  // #1765: identity inventory (login methods + banner) — session-gated
  const [identityInv, setIdentityInv] = React.useState(null)
  const [identityLoading, setIdentityLoading] = React.useState(false)
  const [identityError, setIdentityError] = React.useState('')
  const [profileBusy, setProfileBusy] = React.useState('') // '' | 'oauth' | 'email' | 'unlink' | 'resend'
  const [profileError, setProfileError] = React.useState('')
  // #4029: personal-account deletion — the confirm popup is closed by default
  // and Cancel is a pure local close (no request, no state change).
  const [deleteAccountOpen, setDeleteAccountOpen] = React.useState(false)
  const [deleteAccountBusy, setDeleteAccountBusy] = React.useState(false)
  const [deleteAccountError, setDeleteAccountError] = React.useState('')
  // #4029 item 5: the DELETE response body (teams_deleted / hard_delete_after /
  // note) drives a confirmation shown BEFORE the session ends, so the user is
  // told what was removed instead of landing on the sign-in page.
  const [deleteAccountResult, setDeleteAccountResult] = React.useState(null)
  // #4946 item 3: the GitHub disconnect control's state — open/busy/error plus
  // the endpoint's response body, which the dialog reports honestly (a
  // revocation GitHub did not confirm is never shown as a clean disconnect).
  const [githubDisconnect, setGithubDisconnect] = React.useState({
    open: false, busy: false, error: '', result: null,
  })
  const [deleteAccountDeferredOpen, setDeleteAccountDeferredOpen] = React.useState(false)
  const [githubDisconnectDeferredOpen, setGithubDisconnectDeferredOpen] = React.useState(false)
  // #2392 (a11y): focus-restore holder for the disconnect dialog — the opener
  // is captured at the gesture and every close hands focus back instead of
  // dropping it on <body>.
  const githubDisconnectRestoreRef = React.useRef(null)
  // #8670 (a11y): the #2577 APG containment set for the disconnect dialog. The
  // card lives in `githubDisconnect.js` (which must stay hook-free — its
  // `node --test` guard invokes it as a plain function), so the inert effect is
  // HERE, where the open state and every close path already are, and the node is
  // handed down as a ref prop.
  const githubDisconnectDialogRef = React.useRef(null)
  const githubDisconnectInertRef = React.useRef(null)
  // #8670 (a11y): the inert effect itself is declared BELOW, next to the other
  // derived containment flags (`githubDisconnectArmed` / `deleteAccountArmed`) —
  // it must be keyed on a flag that carries BOTH the dialog's render gate and the
  // open-bit, and that flag can only be declared after `tab` / `team` / `authMode`.
  // #4029 (a11y) applied to #4946: while the disconnect request is in flight
  // BOTH dialog buttons are disabled, which drops focus to <body>. Reclaim it
  // for the dialog container (tabIndex -1), guarded on activeElement === body so
  // focus the user moved is never stolen.
  React.useEffect(() => {
    if (!githubDisconnect.open || !githubDisconnect.busy) return
    const raf = requestAnimationFrame(() => {
      if (typeof document === 'undefined') return
      if (document.activeElement !== document.body) return
      const dlg = document.getElementById('github-disconnect-dialog')
      if (dlg) dlg.focus()
    })
    return () => cancelAnimationFrame(raf)
  }, [githubDisconnect.open, githubDisconnect.busy])
  // #2392 (a11y): focus-restore holder — the opener is captured at the gesture
  // and every non-logout close hands focus back instead of dropping it on
  // <body>.
  const deleteAccountRestoreRef = React.useRef(null)
  // #8670 (a11y): the #2577 APG containment set for the account-deletion dialog —
  // held here for the same reason as the disconnect dialog above (the module is
  // hook-free so its plain-function guard keeps working).
  const deleteAccountDialogRef = React.useRef(null)
  const deleteAccountInertRef = React.useRef(null)
  // #8670 (a11y): the inert effect is declared BELOW with the other derived
  // containment flags, for the reason recorded on `githubDisconnectArmed`.
  // #4029 (a11y): while the DELETE is in flight BOTH dialog buttons are
  // disabled, which drops focus to <body>. Reclaim it for the dialog container
  // (tabIndex -1) — guarded on activeElement === body, mirroring the account
  // menu's outside-click reclaim, so focus the user moved is never stolen.
  React.useEffect(() => {
    if (!deleteAccountOpen || !deleteAccountBusy) return
    const raf = requestAnimationFrame(() => {
      if (typeof document === 'undefined') return
      if (document.activeElement !== document.body) return
      const dlg = document.getElementById('delete-account-dialog')
      if (dlg) dlg.focus()
    })
    return () => cancelAnimationFrame(raf)
  }, [deleteAccountOpen, deleteAccountBusy])
  const [reauthOpen, setReauthOpen] = React.useState(false)
  const reauthDialogRef = React.useRef(null)
  const [reauthBusy, setReauthBusy] = React.useState(false)
  const [reauthError, setReauthError] = React.useState('')
  const [reauthPasswordMode, setReauthPasswordMode] = React.useState(false)
  const [recoveryDismissed, setRecoveryDismissed] = React.useState(() => {
    try { return localStorage.getItem('tt_recovery_dismissed') === '1' } catch { return false }
  })
  // pending action resumed after a re-auth round (change-email gate, #1765)
  const pendingReauthRef = React.useRef(null)
  // #2479: re-auth attempt counter (max 1 per session for password re-auth;
  // OAuth round-trips naturally reset via full page navigation)
  const reauthAttemptRef = React.useRef(0)
  // #2479 code-review fix P1: tracks that we're re-executing a pending action
  // after successful re-auth (prevents infinite loop if the API returns 403 again)
  const reauthRetriedRef = React.useRef(false)
  // #2392 (a11y): focus-restore holder for ReauthDialog — the trigger
  // (add-email submit / unlink button) is captured at the gesture start;
  // on close the dialog hands focus back instead of dropping it on <body>.
  const reauthRestoreRef = React.useRef(null)
  React.useEffect(() => () => cancelDeferredRestore(reauthRestoreRef), [])
  // #2392 (a11y): every reauth close path (Escape/backdrop/✕ from the
  // dialog, password success, MAX-attempts bail, provider round-trip with no
  // pending action) restores focus to the trigger. Opens capture separately
  // at each site (see handleAddEmail / handleUnlink) because the trigger may
  // be disabled mid-flight by the time the dialog actually opens.
  function closeReauth() {
    setReauthOpen(false)
    setProfileBusy('')
    // #2392 a11y: defer restoreFocus to after React commits the busy-clearing
    // update — a disabled trigger button is not focusable.
    // #2577: the deferral also lands AFTER ReauthDialog's inert cleanup.
    // #17518: the deferred restore is guarded — if the user has moved focus to
    // another control by the time the frame fires, it drops the restore
    // instead of stealing focus, and re-capturing the trigger cancels it.
    deferRestoreFocus(reauthRestoreRef)
  }
  // #1765 review P1: the pre-reauth session user id (verify the provider
  // round-trip didn't switch accounts before resuming the pending action)
  const beforeUidRef = React.useRef(null)
  // #1765 review-fix: flips true once the session has been loaded (the link-
  // flow commit effect must NOT run before sessionTokenRef is populated —
  // it would silently never fire on the OAuth return)
  const [sessionBooted, setSessionBooted] = React.useState(false)
  const lastIdentityFetchRef = React.useRef(0)
  // #1148-ux: last auth method (login card "Last used" pills). The state
  // reads the legacy app-origin key; the shared helper (called on mount
  // below) performs the one-time migration to the parent-domain cookie so
  // the pill shows on /auth even before the user signs in again (#1511).
  const [lastAuthMethod, setLastAuthMethod] = React.useState(() => {
    try { return window.getLastAuthMethod ? window.getLastAuthMethod() : (localStorage.getItem(LAST_AUTH_METHOD) || '') } catch { return '' }
  })
  // #2246 (ADR-010): the claim-paste input value IS the apiKey state — the
  // ANON (authMode 'apikey') claim screen's paste box, kept in lockstep with
  // the ref so claimSignIn/claimEmailPassword use exactly what's on screen.
  // Session mode never holds a key: the initializer no longer reads the
  // localStorage slot (no residue boot), and the session mount clears the
  // state before the chrome renders.
  const [apiKey, setApiKey] = React.useState('')
  // #1511 (code-review r2, P2): the claim-paste input value IS the apiKey
  // state — keep the ref (read by claimSignIn/claimEmailPassword) in lockstep
  // so the credential used matches what's on screen (no pre-fill mismatch).
  React.useEffect(() => { apiKeyRef.current = apiKey }, [apiKey])
  // #3501/#4054: the dead `authIsSignup`/`authEmail`/`authPassword`/`authBusy`
  // login-card state was removed with its two unreachable handlers (below).
  
// #1511 (code-review P1): claim-intent is IN-FLIGHT ONLY — either the
// ?claim=1 route (the ANON funnel lands here before the key is pasted) or
// a claim key accompanied by the 1h tt_claim_pending marker (an OAuth
// claim in flight). A BARE stale claim key or a BARE stale marker must
// not pin a sessionless user on the claim screen, nor misroute a
// signed-in user to the claim route.
function claimIntentInFlight() {
  const claimKey = (() => { try { return sessionStorage.getItem(CLAIM_KEY_STORAGE) || '' } catch { return '' } })()
  const claimPending = /(?:^|; )tt_claim_pending=/.test(document.cookie)
  const claimParam = new URLSearchParams(window.location.search).get('claim') === '1'
  return claimParam || (!!claimKey && claimPending)
}

  const [authed, setAuthed] = React.useState(false)
  // #15900: shared one-click interest session for the signed-in account.
  const [demandSession, setDemandSession] = React.useState(createDemandSession)
  React.useEffect(() => {
    if (!authed) setDemandSession(createDemandSession())
  }, [authed])
  // #1559: a session-resolution / mount or team-load failure (e.g. 429 rate
  // limit, 5xx, suspension) must surface an actionable error — never the
  // silent "Redirecting to the sign-in page…" shell (which does NOT redirect
  // and left users stuck).
  const [mountError, setMountError] = React.useState('')
  const [team, setTeam] = React.useState(null)
  const [keys, setKeys] = React.useState([])
  // #3783 (review P2): `keys` initialises to [] — indistinguishable from a
  // loaded-but-empty org. This flag marks whether the rows payload has actually
  // ARRIVED, so the connect gate can render a wait state instead of a mint CTA
  // in the window where a slow/failed GET /v1/team/keys would otherwise resolve
  // 'mint' and can burn the plan's last key slot.
  const [keysLoaded, setKeysLoaded] = React.useState(false)
  // #3783 (review P2): `keysLoaded` flips on SUCCESS only, so it cannot tell
  // "still in flight" from "the GET failed". The connect gate's 'loading' arm
  // therefore had no failure exit — a failed or hanging keys read left the
  // wizard on a dead wait (no mint, no action, reload-only). `keysLoadError`
  // carries the failure so the gate resolves 'error' (a retryable state, still
  // no mint); `keysLoadSlow` bounds a request that never settles at all (a hang
  // never reaches loadAll's catch), degrading the wait to that same retry.
  // `keysLoadNonce` re-arms the bound on every event that starts a fresh read:
  // `keysLoaded` stays false across a retry AND across a team switch, so the
  // flag alone would not restart the clock (see resetKeysLoadUnresolved below).
  const [keysLoadError, setKeysLoadError] = React.useState('')
  const [keysLoadSlow, setKeysLoadSlow] = React.useState(false)
  const [keysLoadNonce, setKeysLoadNonce] = React.useState(0)
  React.useEffect(() => {
    if (keysLoaded) { setKeysLoadSlow(false); return undefined }
    const t = setTimeout(() => setKeysLoadSlow(true), KEYS_LOAD_SLOW_MS)
    return () => clearTimeout(t)
  }, [keysLoaded, keysLoadNonce])
  // #3783 (review P2, second pass): clear the unresolved keys-read state AND
  // re-arm the wait bound, for EVERY event that starts a fresh read (logout, a
  // team switch, the wizard's retry). `keysLoaded` is false both while a read is
  // IN FLIGHT and after it FAILED (it flips on success only), so a caller
  // cannot restart the effect's timer by touching that flag: the deps stay
  // Object.is-equal, the effect does not re-run, and no timer is scheduled. The
  // nonce is the re-arm trigger. Without it a team switch cleared `keysLoadSlow`
  // while leaving the deps untouched — the new team's `loadAll('')` could then
  // hang with the bound already spent and nothing left to fire, so the wait
  // state had no action forever (the same dead wait this bound exists to
  // prevent). Shared with the retry so the two cannot drift. The behaviour is
  // EXECUTED by keysLoadRearmExec.test.js (the effect, these deps, this body).
  function resetKeysLoadUnresolved() {
    setKeysLoadError('')
    setKeysLoadSlow(false)
    setKeysLoadNonce((n) => n + 1)
  }
  const [sessions, setSessions] = React.useState([])
  // #3520 (§8, the Captured-sessions screen's own state contract): whether a
  // sessions read has EVER landed for the current team. `sessions === []` is
  // ambiguous on its own — the fetch failing and an org with no captures both
  // leave an empty array — so the card rendered "No captured sessions yet" for
  // a failed read. This is the discriminator the honest fetch-error arm reads.
  const [sessionsLoaded, setSessionsLoaded] = React.useState(false)
  const [error, setError] = React.useState('')
  const [busy, setBusy] = React.useState(false)
  const [newKey, setNewKey] = React.useState(null)
  const [newKeyName, setNewKeyName] = React.useState('') // key-label: label for the next minted key
  // #2426: expiry choice for the next minted key (presets 30d default /
  // 60d / 90d / 1y / Custom date / Never). Sent as expires_in days; Never
  // sends NO expiry param (absent = never, legacy mint shape preserved).
  const [newKeyExpiryPreset, setNewKeyExpiryPreset] = React.useState('30')
  const [newKeyExpiryDate, setNewKeyExpiryDate] = React.useState('')
  // #17295 (Wave 0): access + graph scope for the next minted key.
  // #17317 (Wave 2): full "Writes to" + "Also reads" controls.
  const [newKeyWritesTo, setNewKeyWritesTo] = React.useState(KEY_GRAPH_ALL)
  const [newKeyReadsMode, setNewKeyReadsMode] = React.useState(KEY_READS_NONE)
  const [newKeyReadGraphIds, setNewKeyReadGraphIds] = React.useState([])
  // #17585: reusable PermissionMatrix state for the unified Create API key modal.
  const [newKeyMatrix, setNewKeyMatrix] = React.useState(() => ({
    mode: 'all',
    allCaps: { ...emptyCaps(), read: true, write: true, delete: true },
    graphs: {},
    spaces: {},
  }))
  // #17585 / #17584: re-authenticated Organization / Graph export dialog + custom reauth copy.
  const [exportDialog, setExportDialog] = React.useState({
    open: false,
    orgId: '',
    orgName: '',
    graphId: null,
    graphName: '',
    format: 'tortoise',
    liveOnly: false,
    excludeEpisodic: false,
    busy: false,
    error: '',
    notice: '',
  })
  const exportReqRef = React.useRef(0)
  const exportDialogRestoreRef = React.useRef(null)
  const exportDialogRef = React.useRef(null)
  const [reauthReason, setReauthReason] = React.useState('')
  const [permGraphId, setPermGraphId] = React.useState('')
  // #2426: the show-once card's authoritative server echo of the minted
  // key's expiry (ISO string, or null = Never). Cleared wherever newKey is.
  const [newKeyExpiresAt, setNewKeyExpiresAt] = React.useState(null)
  // #2735: rotate's one-time replacement reveal — per team since #4429, one
  // record per team that rotated a key: {plaintext, expiresAt, warning,
  // refusal}.
  // DELIBERATELY separate state from newKey/newKeyExpiresAt (the create
  // modal's key): opening and cancelling the create modal must never destroy
  // an unread rotate replacement whose old key is already revoked (#2392
  // class "a click must not destroy the one-time secret").
  //
  // WHY IT IS KEYED BY TEAM, AND WHY A SWITCH NO LONGER CLEARS IT (#4429).
  // Rotate is a DESTRUCTIVE server call: `POST /v1/team/keys/{id}/rotate` mints
  // the replacement and revokes the displaced row in ONE operation (#4355),
  // and its response is the ONLY delivery of the replacement's plaintext
  // (hash-only server-side — "shown once"). A team switch across that RTT used
  // to hit the stale-response guard and drop the plaintext, so the old key was
  // revoked AND the replacement was unrecoverable: the user lost a working
  // credential and got nothing. The outcome is now tagged with the team that
  // owns it and RETAINED, and the derive block below is the single reader that
  // scopes it — a record renders only for its own team, so retention can never
  // put one team's plaintext under another team's header. Cleared on the
  // record's own Copy & done (the plaintext only — `warning` is not a secret)
  // and on logout.
  //
  // #4355: the `warning` half is the partial-state disclosure. When the
  // destructive leg could not be completed AND its rollback also failed, the
  // response carries `replaced_revoked:false` + a `warning` and BOTH keys are
  // live — a state the user has to act on (the "what is live" surfaces and the
  // count are now one too high), so it gets its own persistent notice rather
  // than riding the transient `error` slot that `loadAll` overwrites. It rides
  // this record so a team switch cannot silently drop it either.
  //
  // #8249: the `refusal` half is the third disclosure — a 2xx whose body
  // carries NO revealable plaintext. There is nothing to retain there (the
  // secret is unrecoverable and the displaced row is already revoked), so what
  // is retained is the MESSAGE: without it, a team switch landing on the RTT
  // left the user told nothing at all about a rotate that destroyed their key.
  // It is a field of its own because `warning` is a partial state (both keys
  // live), not a lost secret — one field for both would muddle the two
  // disclosures. As with the other two, the derive block below is the single
  // reader and it resolves the ACTIVE team's record, so a retained refusal can
  // never render under another team's header.
  const [rotateOutcomes, setRotateOutcomes] = React.useState({})
  // #17112: the one-time read-only public-API key is shown once and must
  // survive a Settings tab switch — SettingsTab unmounts when the tab changes,
  // and a click must not destroy a one-time secret (#2392). Kept per
  // organization so a create in one organization never overwrites another
  // organization's undismissed key (#4429).
  const [publicApiKeysByOrg, setPublicApiKeysByOrg] = React.useState({})
  // key-create modal state
  const [keyModalOpen, setKeyModalOpen] = React.useState(false)
  const [keyModalBusy, setKeyModalBusy] = React.useState(false)
  const [keyModalStage, setKeyModalStage] = React.useState('form') // 'form' | 'done'
  // #8670 (a11y): the #2577 APG containment set for the key-create dialog —
  // Tab wrapped inside the card and the background inert, so neither the
  // keyboard nor a screen reader's virtual cursor can leave a dialog that
  // announces itself as modal. Release held in a ref: every close path runs it
  // BEFORE restoreFocus (an element inside an inert subtree is not focusable,
  // so the restore would silently no-op), and the effect cleanup re-runs the
  // same one-shot release harmlessly.
  const keyModalDialogRef = React.useRef(null)
  const keyModalInertRef = React.useRef(null)
  // #2392 minimal set. This dialog had NO focus restore at all before #8670,
  // which was invisible while focus stayed on the opener; once the containment
  // moves focus into the card, closing without a restore would drop it on
  // <body> — a regression, so the restore is part of the set, not an extra.
  const keyModalRestoreRef = React.useRef(null)
  React.useEffect(() => {
    if (!keyModalOpen || typeof document === 'undefined') return undefined
    const el = keyModalDialogRef.current
    if (!el) return undefined
    const release = applyBackgroundInert(el, document)
    keyModalInertRef.current = release
    if (typeof el.focus === 'function'
      && !(el.contains && el.contains(document.activeElement))) el.focus()
    return () => { keyModalInertRef.current = null; release() }
  }, [keyModalOpen])
  // #4330: show-once reveal feedback. `keyCopied` drives the Copy control's
  // "Copied ✓" state and its live-region announcement; `keyCopyFailed` is the
  // clipboard-refused fallback — the key stays on screen, selected for a
  // manual copy (never a silent loss of a shown-once secret, #2392 class).
  const [keyCopied, setKeyCopied] = React.useState(false)
  const [keyCopyFailed, setKeyCopyFailed] = React.useState(false)
  // key-label: inline-rename state (which row is being edited + its draft text)
  const [editingKeyId, setEditingKeyId] = React.useState(null)
  const [showRevokedKeys, setShowRevokedKeys] = React.useState(false)
  const [editingKeyName, setEditingKeyName] = React.useState('')
  const renameCancelRef = React.useRef(false) // key-label: Escape-in-edit suppresses the blur-save
  const [keysTabCapNotice, setCapNotice] = React.useState('') // #1147: tier-cap upgrade prompt (keys tab)
  // #4330 (review P2): the create-key dialog's OWN cap notice. `capNotice` is
  // shared with the rotate path, whose 402 message is rotate-specific ("revoke
  // an unused key first") — advice that is false inside the create dialog. A
  // dedicated slot means the dialog can never render another surface's remedy,
  // and the tab keeps its existing banner lifecycle untouched.
  const [keyModalCapNotice, setKeyModalCapNotice] = React.useState('')
  // Hosted connector OAuth return context is captured BEFORE welcomeMode/wizardStep
  // so reloading from either Settings or Wizard step 3 restores the initiating
  // surface and organization, and strips the URL fragment immediately on mount.
  const [hostedConnectorReturn, setHostedConnectorReturn] = React.useState(() => {
    if (typeof window === 'undefined') return null
    return parseHostedConnectorReturn(window.location.search, window.location.hash)
  })
  const [hostedOAuthReturnCtx] = React.useState(() => {
    if (typeof window === 'undefined' || !hostedConnectorReturn?.sourceType) return null
    try {
      return peekHostedOAuthTx(window.sessionStorage, hostedConnectorReturn.sourceType)
    } catch {
      return null
    }
  })
  const hostedOAuthReturnCtxRef = React.useRef(hostedOAuthReturnCtx)
  const clearHostedConnectorReturn = React.useCallback(() => {
    setHostedConnectorReturn(null)
    if (typeof window !== 'undefined' && window.history?.replaceState) {
      const cleaned = stripHostedConnectorParams(window.location.search)
      const cleanedHash = stripHostedConnectorHash(window.location.hash)
      window.history.replaceState({}, '', `${window.location.pathname}${cleaned}${cleanedHash}`)
    }
  }, [])
  React.useEffect(() => {
    if (!hostedConnectorReturn || typeof window === 'undefined' || !window.history?.replaceState) return
    const cleaned = stripHostedConnectorParams(window.location.search)
    const cleanedHash = stripHostedConnectorHash(window.location.hash)
    if (cleaned !== window.location.search || cleanedHash !== window.location.hash) {
      window.history.replaceState({}, '', `${window.location.pathname}${cleaned}${cleanedHash}`)
    }
  }, [hostedConnectorReturn])
  // #1287: welcome-as-dashboard-subpage — first-time users land on
  // /welcome (key reveal + MCP/SDK chooser); returning users get home.
  const [welcomeMode, setWelcomeMode] = React.useState(
    () => hostedOAuthReturnCtx?.surface === 'wizard'
      || window.location.pathname === '/welcome'
      || window.location.pathname === '/welcome/'
      || window.location.hash === SETUP_HASH
  )
  // #1566: in-app provisioning (first-timers) — the reveal is atomic (A13),
  // so the key is displayed here and never elsewhere.
  const [welcomeProvisioning, setWelcomeProvisioning] = React.useState(false)

  const [welcomeKey, setWelcomeKey] = React.useState('')

  // #1591: the first-data snippet (graph-missing card) — full command with
  // the user's own key (their dashboard, their key; copy-able).
  // #2246 (ADR-010): session mode holds no apiKey — the snippet's key source
  // is (welcomeKey || apiKey): the first-timer's in-memory shown-once reveal,
  // or the anon/key-hold carve-out's apiKey state. Never a localStorage read.
  const snippetKey = welcomeKey || apiKey
  // #3501: rendered display text, not a request header. Built by concatenation
  // so the template never interpolates a live credential into an
  // `Authorization: Bearer <key>` shape — the browser constructs no
  // Authorization header. (The rendered command is byte-identical to the
  // pre-#3501 template: a `\`+newline in a template literal is a line
  // CONTINUATION that renders as nothing, so the source previously collapsed
  // these lines into one; the concatenation preserves that rendered output.)
  const firstDataSnippet = 'curl -X POST https://api.premiselabs.co/v1/points '
    + '  -H "Authorization: Bearer ' + snippetKey + '" '
    + '  -H "Content-Type: application/json" '
    + "  -d '{\"content\":\"hello graph\",\"kind\":\"statement\"}'"
  const [welcomeOrgName, setWelcomeOrgName] = React.useState('')
  const [welcomeGraphName, setWelcomeGraphName] = React.useState('')
  const [welcomeProvisionError, setWelcomeProvisionError] = React.useState('')
  // #2323 (Option B): name-first first-run — the org is provisioned on the
  // org-create step submit (never at mount). welcomeTeamReady marks the
  // just-created org on the first-run path; sessionRef keeps the mount
  // session so the step-1 submit can provision.
  const [welcomeTeamReady, setWelcomeTeamReady] = React.useState(false)
  // #3728: `teams` is HOISTED here (from the graph/team block ~750 lines below)
  // so `welcomeHasOrg` — derived from `welcomeTeamReady` and `teams` — can be
  // declared ABOVE the step-announcement effect and become a LEGAL dep of it.
  // A deps array evaluates eagerly DURING render, so a later-declared const
  // cannot sit in one (the #2426/#2621/#2709 TDZ white-screen) — the same
  // constraint that kept `isBuildFork` body-only until it was hoisted for
  // #3428/#2937. Nothing else moves, and the state is inert until read.
  const [teams, setTeams] = React.useState([])
  const sessionRef = React.useRef(null)
  // #1643/#1692: the getting-started wizard (post-key steps: harness →
  // integrations → skills → seed → done). For first-timers it follows the
  // key reveal; for returning empty-graph users it re-opens at step 0
  // (harness); step-0 Back returns to the orientation card.
  const [wizardStep, setWizardStepRaw] = React.useState(
    () => (hostedOAuthReturnCtx?.surface === 'wizard' ? 3 : 0),
  )
  const [wizardDecideOption, setWizardDecideOption] = React.useState('product')
  const setWizardStep = React.useCallback((n) => { setWizardStepRaw(n); setWizardCopied((c) => (c === 'harness' ? '' : c)); setCopiedStep('') }, [])
  // #14907: NO harness is pre-selected. This used to start as 'claude' (and
  // the mount effect below re-seated any other value on 'pi'), so the whole
  // connect page rendered at once — instructions for a harness the user had
  // not chosen — and the family row visually selected Claude because
  // `harnessFamilyOf(...) || HARNESS_FAMILIES[0]` always resolved a family.
  // There is no stored "previous choice" to restore (the only per-harness
  // record is an analytics beacon), so the default is nothing selected and
  // every per-harness surface is gated on `wizardHarness` being non-null.
  // ⛔ #14907 WAVE 3 (DECISION 13) — THE PICK IS A LIST, NOT ONE LEAF. The owner:
  // "i want that screen to allow me several". The state is the ORDERED set of
  // ticked leaves, and `wizardHarness` below is its PRIMARY (the first ticked) —
  // derived, never stored twice. Every consumer written for the single-leaf model
  // (the prompts, the beacons, the done page's → data-sources mount, the resume
  // path) keeps reading the primary, which is exactly the harness whose blocks
  // come first on the page.
  const [wizardHarnesses, setWizardHarnesses] = React.useState([])
  const wizardHarness = wizardHarnesses[0] ?? null
  // The single-select call sites that survive (the ARCHIVED #1643 rollback render's
  // tab row) mean "this and nothing else", so they get the replacing shim rather
  // than a second piece of state.
  const setWizardHarness = (next) => setWizardHarnesses(next == null ? [] : [next])
  // Ticking/un-ticking one harness. Kept in COMPONENT scope because the picker's
  // family row and its surface row both call it, and because the ORDER is the
  // render order of the groups: a harness the user ticks later renders below the
  // ones already chosen.
  function toggleWizardHarness(leaf) {
    setWizardCopied(''); setCopiedStep(''); setWizardDurableError('')
    setWizardHarnesses((cur) => (cur.includes(leaf) ? cur.filter((h) => h !== leaf) : [...cur, leaf]))
  }
  // #14907 wave 3: block 4 ("Extract agent sessions into memory") is ONE
  // Organization-wide switch — the setting is the org's, not a per-harness one —
  // so it renders in exactly ONE group: the first ticked harness whose install
  // actually writes a recorder. `|| null` keeps that honest for a page whose picks
  // are all teach-human leaves (no recorder anywhere → the block does not render
  // at all, which is the pre-existing rule). Derived at COMPONENT scope because
  // `renderHarnessGroup` (also component scope) needs it and the picker branch
  // cannot pass it down without a second source of truth.
  //
  // #16016 (owner decision 2026-12-13): the owner is now derived in the GROUP
  // (`recordingBlockLeaf(wizardHarnesses, wizardLocalLaneOn)`), because an
  // OAuth-FIRST leaf only writes a recorder once its OPTIONAL local lane is
  // selected. It cannot be declared here: it reads the local-lane state, which
  // is declared after `onboarding` (below) so the closure never touches a
  // later-declared binding (#2426 TDZ class).
  // #15764 (#14907 wave 3 residual): the Organization-wide durable API key is ONE
  // org-wide resource — rendering `wizardKeyAffordance` (and `#wizard-paste-row`)
  // inside every ticked keyed group duplicated `id="wizard-paste-row"`, broke
  // `aria-controls`, and mirrored two inputs on one state. Mirroring
  // `recordingBlockLeaf` above, render the key-creation / paste affordance in
  // exactly ONE keyed group (the first ticked keyed leaf); subsequent keyed
  // groups without an in-memory key point to that shared block above, and once
  // the key is created or pasted every keyed group immediately receives it.
  // #16016: OAuth-FIRST leaves are keyless for the MCP connection, so they do
  // not own the key block — that is the whole change. One derivation, in
  // harnesses.js, so "does this connection need a key" has one answer.
  const keyBlockLeaf = connectKeyBlockLeaf(wizardHarnesses)
  // #14907: which family's surfaces are REVEALED — deliberately separate from
  // the selection, because a family click opens its surfaces without picking
  // one, and single-surface families are selected by their own click. It is
  // also the resume path: returning to this page (the done step links back)
  // with a harness already chosen falls back to that harness's family below,
  // so the selection is visible without a stored copy.
  const [wizardFamilyOpen, setWizardFamilyOpen] = React.useState(null)

  // ⛔ #14907 — the mount effect that used to force a valid leaf is DELETED.
  // It existed only because `wizardHarness` could never be null; a null value
  // IS the "nothing picked yet" state now, and re-seating it on mount would
  // re-create the pre-selection this change removes.

  // ⛔ #2710 — the connect step's auto-open effect was DELETED here. It ran
  // `setKeyModalOpen(true)` on arrival at the connect step when the user had
  // no in-memory key. During the wizard that was an invisible no-op: the
  // shared key-create modal's JSX lives only in the post-welcome dashboard
  // return tree, so the flag sat queued and then popped a stray
  // "Create new API key" modal — with the API Keys tab's 30-day expiry
  // default — the instant the user exited the wizard. The connect step now
  // owns its key affordance inline (see wizardNoKeyAffordance below: mint
  // CTA + paste row, mint always No-expiration) and never touches the shared
  // modal, so `keyModalOpen` cannot leak past the wizard. Deleting the effect
  // also retires the #2426/#2621/#2709 TDZ hazard it carried (its deps array
  // could not safely list the later-declared harnessKey). The
  // tdzDepsTripwire analyzer still guards the whole file against that class.
  const [wizardCopied, setWizardCopied] = React.useState('')
  // #2328/#2912: Codex has two surfaces — CLI (shell) and Desktop (GUI app,
  // NO terminal, does not inherit shell exports). Since #2912 the SURFACE is
  // the leaf `wizardHarness` value ('codex' vs 'codexDesktop') chosen by the
  // two-level harness chooser, so the old parallel `wizardCodexDesktop`
  // boolean (a second place a surface choice could get stuck) is gone.
  const [wizardGithub, setWizardGithub] = React.useState({ connected: false, repos: null, busy: false, org: null })
  const wizardGithubPollRef = React.useRef(null)  // #1643 review P1: the status poll handle (hoisted so Cancel/unmount can stop it)
  // #1728 Slice 3: the Memory-sources surface (wizard step-1 + Overview
  // panel share ONE implementation). Full onboarding state drives the three
  // toggles (issues / docs / sessions).
  const [onboarding, setOnboarding] = React.useState(null)
  const [onboardingOrgId, setOnboardingOrgId] = React.useState('')
  const [onboardingLoading, setOnboardingLoading] = React.useState(true)
  const [issuesWantOn, setIssuesWantOn] = React.useState(false)  // on-but-not-connected (inline Connect shown)
  const [docsWantOn, setDocsWantOn] = React.useState(false)      // docs toggle-on reveals the Index-docs action
  const [indexJob, setIndexJob] = React.useState(null)           // github re-poll job status (bounded poll)
  const [docsJob, setDocsJob] = React.useState(null)             // docs job status (bounded poll)
  const [indexBusy, setIndexBusy] = React.useState(false)
  const [docsBusy, setDocsBusy] = React.useState(false)
  const [memoryBusy, setMemoryBusy] = React.useState('')          // 'issues' | 'docs' | 'sessions' | ''
  const [memoryErrors, setMemoryErrors] = React.useState({})      // per-ROW errors (role=alert) — never the global banner
  const indexPollRef = React.useRef(null)
  const docsPollRef = React.useRef(null)
  // #1926: the id of the LIVE index/docs job whose poll callbacks may apply.
  // A superseded job's late tick — or a completion that lands AFTER the
  // source was toggled off — compares its own id against this and drops out.
  // Clearing `indexJob`/`docsJob` alone could not stop a callback already in
  // flight; this is the identity the guard reads.
  const indexJobIdRef = React.useRef(null)
  const docsJobIdRef = React.useRef(null)
  // #1845: source-scope selector state (shared by the docs + issues rows).
  // reposList = SHORT repo names from GET /v1/onboarding/github/repos (loaded
  // once when connected); branchLists[repo] = branches for a repo (lazy-loaded
  // from GET /v1/onboarding/github/branches when the repo is selected).
  // docsScope/issuesScope carry the per-row selection: `repos: []` = "All
  // repos"; a non-empty list = exactly those repos. docsScope.branches[repo]
  // is the per-repo branch choice ('' = default main/master fallback,
  // 'all' = every branch, else a branch name).
  const [reposList, setReposList] = React.useState([])
  const [reposLoaded, setReposLoaded] = React.useState(false)
  const [branchLists, setBranchLists] = React.useState({})
  const [docsScope, setDocsScope] = React.useState({ repos: [], branches: {} })
  const [issuesScope, setIssuesScope] = React.useState({ repos: [] })
  // #1843 (Slice 2b): org-level GitHub issue analysis settings, hydrated from
  // onboarding on the same team-scoped one-shot guard as issuesScope. The
  // three-way lookback choice is local UI state (90-day default / custom days
  // / lifetime) because Last 90 days and Custom days share the wire mode
  // "days"; keeping the choice avoids snapping Custom back to the default
  // when its value is still 90.
  const [issueAnalysis, setIssueAnalysis] = React.useState(ISSUE_ANALYSIS_DEFAULT_SETTINGS)
  const [issueAnalysisChoice, setIssueAnalysisChoice] = React.useState(ISSUE_ANALYSIS_WINDOW_CHOICES.DAYS_90)
  // #1893: persist source-scope selections as allowlisted onboarding_state
  // keys (github_issues_scope / github_docs_scope). scopeReadyRef gates the
  // persist path — nothing persists until the initial GET resolves + the
  // one-shot hydration below has seeded. hydratedOrgIdRef keys hydration
  // to ONE pass per team session: refreshOnboarding() re-fires after every
  // reindex/docs run + finishWelcomeLoads, so seeding inside it would
  // clobber newer selections with the stale server value.
  const hydratedOrgIdRef = React.useRef(null)
  const scopeReadyRef = React.useRef(false)
  // #1893 (code-review P1): onboarding state is TEAM-scoped — during a team
  // switch the `onboarding` object is momentarily the PREVIOUS team's. This
  // stale flag (set by switchTeam, cleared when refreshOnboarding resolves)
  // blocks the scope hydration effect until the new team's state lands, so
  // the new team never seeds from (or persists over) the old team's scope.
  const onboardingStaleRef = React.useRef(false)
  // #3428/#2937 (lane B3, review cycle 5 item 3): monotonic guard for
  // refreshOnboarding. `Promise.race` abandons the 15 s refresh but does not
  // CANCEL it, so a refresh started before a connection landed could resolve
  // AFTER a newer refresh that observed it and apply the OLDER projection —
  // flipping serverHarnessConnected true → false (the connected screen reverted
  // to "Not connected yet", and the poll charged a failure although a refresh
  // HAD applied). Every call takes a sequence number here; a response whose
  // request was superseded by a NEWER issued request is dropped, never applied.
  const onboardingRefreshSeqRef = React.useRef(0)
  // #14907 wave 3: the last projection the server actually SERVED and we APPLIED.
  // The advance handler must decide "is this harness connected?" from the refresh
  // it just made, and `setOnboarding` does not update the `onboarding` closure
  // under it — reading the state there would decide from the PREVIOUS projection
  // and warn a user whose agent connected two seconds ago. A ref is the honest
  // shape: it is the same value `setOnboarding` receives (written beside it, in
  // the one place a projection may be applied), never a second source of truth.
  const onboardingLatestRef = React.useRef(null)
  // #1893 (scope-verify P1): PER-KEY pre-hydration touch tracking — a touch
  // on ONE key must never suppress seeding of the OTHER, and must never
  // persist the other key's un-seeded default over its stored server value.
  const scopeTouchedRef = React.useRef({ issues: false, docs: false })
  // #1893: a failed repos fetch must never be treated as an empty org —
  // hydration (and therefore pruning) is skipped and NOT latched, so a
  // reload re-attempts; nothing gets clobbered server-side.
  const [reposLoadFailed, setReposLoadFailed] = React.useState(false)
  // #1893: _update_onboarding_state is a WHOLE-STATE read-modify-write
  // (non-atomic) — issues + docs PATCHes must serialize against each other,
  // so a SINGLE shared FIFO queue (per-key queues would still race cross-key).
  // NOTE: this serializes DASHBOARD writers only — server-side writers (the
  // index job's cursor updates) run their own RMW and can still interleave
  // (pre-existing infra limitation, #1827; not introduced by this PR).
  const scopePersistQueueRef = React.useRef(Promise.resolve())

  // #1893 (code-review P1): ALL onboarding-state / github / index calls pin
  // the SELECTED team (the server defaults to memberships[0] without it) — a
  // multi-membership user must read/write the team the scope surface shows.
  // orgIdRef mirrors currentOrgId but is set synchronously in switchTeam
  // (no render closure race). ONE helper for every call site keeps the
  // surface consistent — a partially-pinned surface makes toggles write one
  // team and read another (review P1: toggleSessionRecording wrote
  // memberships[0] while its follow-up refreshOnboarding read the selected
  // team). Only called post-render (handlers/effects), so the orgIdRef
  // binding below is always initialized.
  function onboardingTeamQ(sep = '?') {
    return orgIdRef.current ? `${sep}org_id=${encodeURIComponent(orgIdRef.current)}` : ''
  }

  function persistScope(payload, onPersisted, onFailed) {
    // fire-and-forget: a failed persist never blocks the UI; the next
    // change re-persists the full list. #16014 review: "persisted" is only
    // advanced once the PATCH RESOLVES (`onPersisted`), so a swallowed
    // failure cannot make the next identical selection a silent no-op.
    // #1893 (code-review P1): capture the team at CALL time — the queue
    // drains asynchronously, and a switchTeam before flush must NOT retarget
    // a queued PATCH (built with team A's scope) at team B. Evaluated here,
    // before the .then(), so team+payload stay paired.
    const _teamQ = onboardingTeamQ()
    scopePersistQueueRef.current = scopePersistQueueRef.current
      .then(() => api(`/v1/onboarding/state${_teamQ}`, { method: 'PATCH', useSession: true,
        body: JSON.stringify(payload) }))
      .then((resp) => { if (onPersisted) onPersisted(resp) })
      .catch((e) => { if (onFailed) onFailed(e) })
  }

  // scope-verify P2: mirror the latest selection in refs so the hydration
  // effect's touched-branch never serializes a STALE closure value (the
  // effect deps deliberately omit issuesScope/docsScope; the refs make the
  // persist ordering-independent of React passive-effect flush timing).
  const issuesScopeRef = React.useRef({ repos: [] })
  const issueAnalysisRef = React.useRef(ISSUE_ANALYSIS_DEFAULT_SETTINGS)
  const issueAnalysisPersistedJsonRef = React.useRef(ISSUE_ANALYSIS_DEFAULT_WIRE_JSON)
  // Latest queued/requested wire JSON: dedupes identical changes while a
  // queued PATCH is still in flight (the persisted marker only advances on
  // success, so it cannot dedupe an in-flight round trip).
  const issueAnalysisRequestedJsonRef = React.useRef(ISSUE_ANALYSIS_DEFAULT_WIRE_JSON)
  // Monotonic per-request generation token: payload JSON alone cannot tell two
  // identical queued requests apart when a later one has the same value.
  const issueAnalysisRequestSeqRef = React.useRef(0)
  const issueAnalysisChoiceRef = React.useRef(ISSUE_ANALYSIS_WINDOW_CHOICES.DAYS_90)
  const issueAnalysisTouchedRef = React.useRef(false)
  const issueAnalysisDirtyFieldsRef = React.useRef({})
  // Issue-analysis settings depend only on the team's onboarding projection
  // (not the repo list), so they hydrate on their own team-scoped guard and
  // have their own persist gate.
  const analysisReadyRef = React.useRef(false)
  const hydratedAnalysisOrgIdRef = React.useRef(null)
  const docsScopeRef = React.useRef({ repos: [], branches: {} })
  // #16014: track the last hydrated/persisted wire JSON separately from UI
  // state so Selected-mode-with-0-repos stays purely local (never overwriting
  // a persisted selection with []), while switching back to All repos still
  // detects the real wire diff against the persisted value.
  const issuesPersistedJsonRef = React.useRef('[]')
  const docsPersistedJsonRef = React.useRef('[]')

  function handleIssuesScopeChange(next) {
    issuesScopeRef.current = next
    setIssuesScope(next)
    if (!isScopePersistable(next)) return
    const nextJson = JSON.stringify(serializeIssuesScope(next))
    if (nextJson === issuesPersistedJsonRef.current) return
    scopeTouchedRef.current.issues = true
    if (shouldPersist(scopeReadyRef.current)) {
      const wire = serializeIssuesScope(next)
      persistScope({ github_issues_scope: wire },
        () => { issuesPersistedJsonRef.current = JSON.stringify(wire) })
    }
  }

  function handleDocsScopeChange(next) {
    docsScopeRef.current = next
    setDocsScope(next)
    if (!isScopePersistable(next)) return
    const nextJson = JSON.stringify(serializeDocsScope(next))
    if (nextJson === docsPersistedJsonRef.current) return
    scopeTouchedRef.current.docs = true
    if (shouldPersist(scopeReadyRef.current)) {
      const wire = serializeDocsScope(next)
      persistScope({ github_docs_scope: wire },
        () => { docsPersistedJsonRef.current = JSON.stringify(wire) })
    }
  }

  // #1843 (Slice 2b): seed the issue-analysis settings from the team's
  // onboarding projection (absence = server defaults).
  function seedIssueAnalysisSettings(onboardingState) {
    const seeded = hydrateIssueAnalysisSettings(onboardingState)
    const choice = windowChoiceFor(seeded)
    const seededJson = JSON.stringify(serializeIssueAnalysisSettings(seeded))
    issueAnalysisRef.current = seeded
    issueAnalysisChoiceRef.current = choice
    issueAnalysisPersistedJsonRef.current = seededJson
    issueAnalysisRequestedJsonRef.current = seededJson
    setIssueAnalysis(seeded)
    setIssueAnalysisChoice(choice)
    setMemoryErrors((e) => (e.analysis ? { ...e, analysis: '' } : e))
  }

  function handleIssueAnalysisChange(next, choice, explicitDays = false) {
    const normalized = normalizeIssueAnalysisSettings(next)
    const nextChoice = choice || windowChoiceFor(normalized)
    if (!analysisReadyRef.current) {
      const dirty = issueAnalysisDirtyFieldsRef.current
      const prev = issueAnalysisRef.current
      if (normalized.enabled !== prev.enabled) dirty.enabled = true
      if (normalized.windowMode !== prev.windowMode) dirty.windowMode = true
      if (normalized.windowDays !== prev.windowDays || explicitDays) dirty.windowDays = true
      // An explicit lookback CHOICE change marks the mode dirty so a seeded
      // 'lifetime' cannot win; only an explicit 90-day preset also pins days.
      // Picking Custom days without editing the number keeps the stored days.
      if (nextChoice !== issueAnalysisChoiceRef.current) {
        dirty.windowMode = true
        if (nextChoice === ISSUE_ANALYSIS_WINDOW_CHOICES.DAYS_90) dirty.windowDays = true
      }
    }
    issueAnalysisRef.current = normalized
    issueAnalysisChoiceRef.current = nextChoice
    issueAnalysisTouchedRef.current = true
    setIssueAnalysis(normalized)
    setIssueAnalysisChoice(nextChoice)
    setRowError('analysis', '')
    const wire = serializeIssueAnalysisSettings(normalized)
    const nextJson = JSON.stringify(wire)
    if (nextJson === issueAnalysisRequestedJsonRef.current) return
    if (!shouldPersist(analysisReadyRef.current)) return
    issueAnalysisRequestedJsonRef.current = nextJson
    const reqSeq = issueAnalysisRequestSeqRef.current + 1
    issueAnalysisRequestSeqRef.current = reqSeq
    const _teamAtCall = orgIdRef.current
    const finish = (ok) => {
      if (orgIdRef.current !== _teamAtCall) return
      if (ok) {
        issueAnalysisPersistedJsonRef.current = nextJson
        if (issueAnalysisRequestSeqRef.current === reqSeq) {
          issueAnalysisRequestedJsonRef.current = nextJson
          setRowError('analysis', '')
        }
        return
      }
      // A newer queued change owns the UI now; let its own callback settle it.
      if (issueAnalysisRequestSeqRef.current !== reqSeq) return
      // Revert to the last persisted settings so the control shows what the
      // server actually holds and the same change can be retried.
      const persisted = normalizeIssueAnalysisSettings(
        JSON.parse(issueAnalysisPersistedJsonRef.current))
      issueAnalysisRequestedJsonRef.current = issueAnalysisPersistedJsonRef.current
      issueAnalysisRef.current = persisted
      issueAnalysisChoiceRef.current = choicePreservingCustom(
        persisted, issueAnalysisChoiceRef.current)
      issueAnalysisTouchedRef.current = true
      setIssueAnalysis(persisted)
      setIssueAnalysisChoice(issueAnalysisChoiceRef.current)
    }
    persistScope(wire, () => finish(true), (e) => {
      const wasLatest = issueAnalysisRequestSeqRef.current === reqSeq
      finish(false)
      if (!wasLatest || orgIdRef.current !== _teamAtCall) return
      setRowError('analysis', (e && e.message) || 'Could not update GitHub issue analysis — try again.')
    })
  }
  const [wizardSeedDone, setWizardSeedDone] = React.useState(false)
  const [wizardSeeding, setWizardSeeding] = React.useState(false)
  // #2361 review-r1/r3 (Bug-1): pending invites were only fetched when the
  // account menu opened — a resumer in welcome mode never saw an invitation
  // on the org-create step. Fetch on welcome entry; no once-per-session latch
  // (a failed fetch retries on the next welcome entry, and a mid-session
  // invite appears without reopening the account menu).
  React.useEffect(() => {
    // #2361 review-r2 (P1): sessionRef is only set for teamless first-timers
    // — org-holders resuming welcome never fetched. sessionTokenRef holds the
    // JWT for every authed account. Re-fetch on each welcome entry so a
    // mid-session invite shows up; no once-per-session latch (a failed fetch
    // must retry, not persist a broken row).
    if (welcomeMode && authed && sessionTokenRef.current) {
      loadPendingInvites().catch(() => {})
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [welcomeMode, authed])

  // #1907: seed-step failure must surface INLINE (the global error banner
  // only renders post-welcome) — the message lives here and the retry is the
  // re-enabled 'Seed my graph' button. Cleared on every attempt.
  const [wizardSeedError, setWizardSeedError] = React.useState('')
  const [wizardDone, setWizardDone] = React.useState(false)
  // #2361 review-r2 (P2): done-step honesty — a user who SKIPPED the connect
  // step is 'set up but not connected'; track it so the done step doesn't
  // claim an agent is taking over.
  const [wizardPaused, setWizardPaused] = React.useState(false)
  const wizardCardRef = React.useRef(null)
  // #3428/#2937 (lane B3, owner-approved charter comment 5703012625):
  // `connectedOnceRef` — the session-local "the user told us it's connected"
  // flag — is DELETED. It existed only so the connect step's Continue button
  // could manufacture a connected state, which made the done step claim an
  // agent was taking over on the strength of a click. That is precisely the
  // false `harness-connected` claim this lane removes (#3428 keyed, #2937
  // keyless — one handler, two leaves).
  //
  // `serverHarnessConnected` is now the ONLY source, read straight from the
  // server projection (refreshOnboarding at wizard-open + the step-3 landing
  // refresh keep it fresh).
  //
  // #4646: the read is the SHARED observed-connection predicate
  // (connectionObservation.js), which the Overview's connection card consumes
  // too — the two surfaces state ONE fact. It is deliberately edge-only: a
  // completion verdict (`status === 'complete'` / `onboarding_complete`) is a
  // different thing, and the grandfathered population reaches wire completion
  // with no observed edge. The guard that a graph-down `'unavailable'` string
  // never reads as connected lives in the helper.
  const serverHarnessConnected = harnessConnectionObserved(onboarding)
  // ⛔ #14918 review cycles 9-10: the harness page's success line used to NAME the
  // leaf the user had just clicked. Its PREDICATE is Organization-wide — the
  // shared connection helper reads `completed_steps.includes('harness-connected')`,
  // a step the server files off ANY agent-credentialed write and records no
  // harness for ("An AGENT-credentialed graph write IS the observation") — so the
  // name was never supported by the fact. Cycle 9 tried to rescue it by requiring
  // a flip observed during the visit, and cycle 10 falsified that twice: the name
  // was re-derived from the LIVE pick, so clicking another surface after the edge
  // landed rewrote the sentence to credit a harness that never ran; and the entry
  // snapshot froze at app boot rather than at connect-step entry, so an edge that
  // landed between the boot read and this page was presented as a flip.
  //
  // Both defects are the same mistake: upgrading an Organization-scope observation
  // into a per-harness claim. A sentence about what the ORGANIZATION observed must
  // not carry a per-harness subject, so this page states it plainly and the name
  // stays where a pick is actually established — the harness step's own group
  // heading (`harnessDisplayName(leaf)`), which renders only for a ticked leaf.
  // ⛔ #14907 wave 3 (code-review P2): this used to say "the done step's heading,
  // gated on `harnessPickEstablished`". The done step names NOTHING now
  // (DECISION 12), so that pointer sent the next reader to a heading this PR
  // deleted.
  // `wizardPaused` is set ONLY by a live Skip escape — the connect step's two
  // remaining "Skip for now" navs (the build-fork nav and the cap-remedy nav;
  // the picker's own nav AND the Data-sources step's own Skip were DELETED by
  // #14907) — so it means "the user skipped PAST an optional setup step".
  //
  // ⛔ #14918 review cycle 11: this sentence has now been wrong TWICE, both
  // times overstating the count ("2 when it was 4", then "THREE" when it is
  // two), and both times by counting a call site that no longer exists. The
  // census is two, and `grep -n 'setWizardPaused(true)'` is the check: it
  // returns the two Skip buttons (the build-fork nav and the mint-cap nav)
  // plus this comment. ⛔ Review cycle 13: cycle 11 stated the count correctly
  // but cited LINE NUMBERS for the two buttons — and those numbers were already
  // wrong when written, because the same edit added lines above them. Line
  // numbers in a comment are invalidated by the edit that writes them; the
  // count and the grep are the durable form, so no numbers appear here. A prose
  // census that no test can fail is the exact class this PR kept
  // re-introducing — so the number is stated here and nothing downstream
  // depends on it.
  //
  // ⛔ #14918 review cycle 5: state plainly what this now does, because the
  // rationale above used to claim more than the code delivers. `wizardPaused`
  // used to SELECT a heading — "Setup paused — no connection observed yet" —
  // and #14907 DELETED both observation phrases, so `wizardStageLabel`'s
  // `paused` option is accepted for call-shape compatibility and selects
  // nothing (`wizardFlow.js` returns the same string either way, and
  // `wizardFlow.test.js` pins that both readings agree). `effectivelyPaused`
  // therefore survives as a real value with no string consumer: it is kept
  // because the two Skip call sites still write it and the announcement
  // effect's dep array names it, not because anything reads it. If a future
  // change gives `paused` a consumer again, this is the paragraph to update;
  // until then do not cite it as load-bearing.
  const effectivelyPaused = wizardPaused && !serverHarnessConnected
  // #3428 (lane B3, option (a)): the success screen's capture sentence is
  // DERIVED, never asserted — 'present' | 'future' | 'install-pending' | 'none'
  // (#3782 added the pending state: nothing observed is not a promise). Computed
  // here so the derivation is a plain value (unit-testable without a React
  // harness, which this repo does not have).
  // ⛔ #14907 WAVE 3: the capture CLAIM and its state word were derived here for
  // the last page's success sentence ("Tortoise is capturing your agent's
  // sessions." / "Tortoise will capture … once this machine opts in" / "Session
  // capture: <word>"). That sentence is DELETED with the rest of that page's
  // connection/capture reporting (DECISION 12), so both derivations are gone
  // with it — a derived claim nothing renders is a claim waiting to be
  // re-asserted by the next reader. The per-harness evidence itself has NOT
  // gone: the harness step reads it directly
  // (`harnessConnectionEvidence` in captureStatus.js) for its status strip and
  // its checkmarks, and the Settings rows keep the same vocabulary via
  // `captureStatusLabelForHarness`.
  const wizardFocusInit = React.useRef(false)
  const lastWizardStepRef = React.useRef(-1)  // #2361 r4: focus only on step change
  const onboardingRefreshedAtDoneRef = React.useRef(false)
  // #2361 r4: refresh the server projection when the user lands on the done
  // step (a re-opener may have connected in a prior session) so the paused
  // gate reads fresh server truth.
  React.useEffect(() => {
    if (welcomeMode && authed && wizardStep === 4 && !onboardingRefreshedAtDoneRef.current) {
      onboardingRefreshedAtDoneRef.current = true
      refreshOnboarding().catch(() => {})
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [wizardStep, welcomeMode, authed])
  // #3428/#2937 (lane B3, review cycle 1 P1-4, cycle 2 P1-1): the BUILD fork's
  // not-connected arm promises the connection "shows up here on its own" — so a
  // refresh must live as long as that promise can still come true. It used to be a
  // bounded poll (`maxTries = 5`, ~24 s), after which nothing on the page refetched
  // onboarding: a user who read the promise, switched to their terminal, and filed
  // a memory a minute later came back to a screen frozen on "not connected"
  // FOREVER while the copy claimed the opposite. The effect's own guard is the only
  // stop condition it needs — it ends when the connection lands
  // (`serverHarnessConnected`), the user leaves step 4, or the wizard unmounts — so
  // the try cap was the one thing making the sentence false. `refreshOnboarding`
  // owns the team-identity guard, so every attempt is pinned to the org on screen.
  // ⛔ #14907 wave 3 (code-review P2): scoped to the BUILD fork. DECISION 12 made
  // the self fork's last page a success screen that names no connection state at
  // all, so nothing there renders this poll's result (the stall notice is
  // `!serverHarnessConnected && isBuildFork`) and the poll was ~900 GETs/hour on a
  // page the owner ruled is finished — "the snapshot shows up on its own" is the
  // build arm's standing promise, and it is now the only one.
  // review cycle 3 (P2-8): that promise also cannot be kept by a failing
  // refresh, and the old loop retried every 4 s forever with no counter, no
  // backoff and no surface (the global error banner does not render in welcome
  // mode). Consecutive failures now back off exponentially, and past a small
  // threshold a quiet line states that we cannot check right now.
  // review cycle 3 (P2-9): a HIDDEN tab throttles setInterval to ~1/min, so a
  // user who tabs to their terminal and back can face a stale not-connected
  // body even though the state already changed. Ticks are skipped while the
  // document is hidden, and the document becoming visible again (or regaining
  // focus) fires one immediate refresh.
  // #3428/#2937 (lane B3, review cycle 5 item 4): `wizardForkChosen` and the
  // `wizardFork` / `isBuildFork` derivation are HOISTED above the effects that read
  // them so `isBuildFork` can be a DEP. It was previously read in the effect BODY
  // only (a later-declared const cannot sit in a deps array without the
  // #2426/#2621/#2709 TDZ white-screen), so when `onboarding.fork` flipped to
  // 'build' while the user sat on step 3 the <h1> re-rendered to "No connection
  // observed yet" while the sr-only announcement kept "Not connected yet" — none
  // of the effect's other deps change on that flip. Both surfaces must share the
  // one derivation; declaring the consts here makes the dep legal.
  // ⛔ #14907 wave 3 (code-review P2): they are hoisted ABOVE THE STEP-4 POLL as
  // well, because that poll is the build fork's alone now (see its guard) and its
  // dep must be legal for the same reason.
  const [wizardForkChosen, setWizardForkChosen] = React.useState('')  // 'self' | 'build' | '' — the LOCAL echo of the pick (#2407: 'unsure' never sets it; fork stays None so the card keeps asking)
  const wizardFork = wizardForkChosen || (onboarding && onboarding.fork) || ''
  // A REAL answer — never the graph-down sentinel. `flow_unavailable()` serves
  // every FLOW key as the string 'unavailable', which is truthy and not 'build',
  // so a bare truthiness test on `wizardFork` would narrate a choice nobody made
  // (#14907 stage 6 final review, P2). Both the summary paragraph and the
  // completion lock key on THIS.
  const forkAnswered = wizardFork === 'self' || wizardFork === 'build'
  const isBuildFork = wizardFork === 'build'
  // A key limit is relevant to key setup. Keep the chooser and hosted OAuth
  // instructions available, including a mixed selection. For a keyed-only
  // selection keep the existing paste/skip remedy (#14907).
  const capNotice = !welcomeMode || isBuildFork || (wizardHarness && wizardHarnesses.every(h => !harnessMcpKeyless(h)))
    ? keysTabCapNotice : ''
  const wizardConnectPollRef = React.useRef(null)
  const wizardConnectPollFailsRef = React.useRef(0)
  const wizardConnectPollSuccessesRef = React.useRef(0)
  const wizardConnectPollNextAtRef = React.useRef(0)
  const wizardConnectPollInFlightRef = React.useRef(false)
  const [wizardConnectPollStalled, setWizardConnectPollStalled] = React.useState(false)
  React.useEffect(() => {
    // ⛔ #14907 wave 3 (code-review P2): the fork term comes FIRST — this poll is
    // the build fork's alone now (DECISION 12 gave the self fork a success screen
    // that renders nothing this poll can change).
    if (!isBuildFork) return
    if (!(welcomeMode && authed) || wizardStep !== 4 || serverHarnessConnected) return
    // review cycle 4 (item 9): the failure/stall state was NEVER reset, so it
    // out-lived the effect that produced it. Reachable false state: a user sees
    // ≥3 failed checks, presses Back, re-enters step 3, and the connection
    // lands via a NON-poll refresh (the step-3 landing refresh) — the effect
    // tears down with nothing polling, yet the CONNECTED screen still printed
    // "we'll keep trying". The stale `nextAt` also delayed the first re-entry
    // check by up to 60 s. Reset every ref/flag on setup; the render also gates
    // the notice on `!serverHarnessConnected` (belt and braces).
    wizardConnectPollFailsRef.current = 0
    wizardConnectPollSuccessesRef.current = 0
    wizardConnectPollNextAtRef.current = 0
    wizardConnectPollInFlightRef.current = false
    setWizardConnectPollStalled(false)
    // review cycle 5 (items 2 + 3): this effect's async work must be
    // CANCELLABLE. `active` is flipped false in the cleanup and every callback
    // returns on it; `connectTimeout` is the 15 s race timer, now CLEARED on
    // teardown. Before this the timer always fired — after teardown it could
    // clear a LATER generation's in-flight guard (starting a concurrent check,
    // breaking single-flight) and render the stall notice on a healthy poll.
    let active = true
    let connectTimeout = null
    const wizardConnectTick = (force = false) => {
      // #3428/#2937 (lane B3, review cycle 7 item 2): the tick is a QUEUED
      // interval callback — clearing the handle in the cleanup cannot recall an
      // invocation the timer already queued. That stale tick used to set the
      // SHARED in-flight ref, arm its own closure timer and fire a real request,
      // then hit `if (!active) return` in its `.then` BEFORE releasing the ref —
      // so the next generation's every tick returned at the in-flight guard and
      // the poll died silently while the screen kept asserting a live update.
      // The teardown guard is the tick's FIRST statement, before any ref write.
      if (!active) return
      if (document.hidden) return
      // review cycle 5 (item 9): `force` — the visibility/focus handler —
      // bypasses the schedule below, so a landing connection still surfaces
      // immediately even while the not-connected success backoff is holding.
      if (!force && Date.now() < wizardConnectPollNextAtRef.current) return
      // review cycle 4 (item 10): with no in-flight guard every 4 s tick stacked
      // another refresh behind a slow/hung response, and with no timeout a
      // request that never settled left the failure counter untouched — so
      // neither the backoff nor the stall notice ever ran while the screen kept
      // promising the connection "shows up here the moment it does". One check
      // at a time, and a 15 s ceiling that counts as a failed check.
      if (wizardConnectPollInFlightRef.current) return
      wizardConnectPollInFlightRef.current = true
      // review cycle 6 (item 5): the PREVIOUS check's race timer may still be
      // pending — a check that settled through `refreshOnboarding()` never
      // cleared it, so the next tick overwrote the handle and the cleanup could
      // only ever clear the newest one. Drop the stale handle BEFORE arming.
      if (connectTimeout) { clearTimeout(connectTimeout); connectTimeout = null }
      const wizardConnectCheck = Promise.race([
        refreshOnboarding(),
        new Promise((resolve) => { connectTimeout = setTimeout(() => resolve(false), 15000) }),
      ]).catch(() => false)  // a rejection must clear the in-flight guard, not freeze the poll
      wizardConnectCheck.then((outcome) => {
        // review cycle 6 (item 5): clear THIS check's timer the moment it
        // settles, whichever arm won — the cleanup alone only saw the last handle.
        if (connectTimeout) { clearTimeout(connectTimeout); connectTimeout = null }
        if (!active) return  // review cycle 5 (item 2): a torn-down generation must not mutate a later poll
        wizardConnectPollInFlightRef.current = false
        // review cycle 6 (item 4): a SUPERSEDED response is NEUTRAL — it did not
        // land, so it must not bank a success, and it did not fail, so it must
        // not charge a failure. Either charge makes the stall signal lie: a
        // genuinely failing endpoint could have its notice suppressed by a
        // concurrent refresh (a step-3 landing refresh, a job `onDone`, a
        // toggle) that superseded the poll's own check.
        if (outcome && outcome.superseded) return
        const landed = !!(outcome && outcome.applied)
        if (landed) {
          wizardConnectPollFailsRef.current = 0
          setWizardConnectPollStalled(false)
          // review cycle 5 (item 9): `landed` means the projection was APPLIED
          // — while this effect is still mounted it therefore observed NO
          // connection. A flat 4 s cadence is ~900 GETs/hour for a user parked
          // on the done step, so after a few consecutive not-connected
          // successes ease off (capped like the failure arm). A forced tick
          // (tab focus/visibility) still checks immediately.
          // review cycle 6 (item 7): the success cap is 20 s, not 60 s. The body
          // on this screen makes a STANDING promise ("it shows up here the
          // moment it does") and the stall flag is false here, so the softened
          // branch never renders; `force` fires only on focus/visibility, which
          // does NOT fire for a user who keeps the dashboard visible on a second
          // monitor and works in a terminal. A 60 s cap let the screen assert
          // immediacy for a whole minute.
          const successes = wizardConnectPollSuccessesRef.current + 1
          wizardConnectPollSuccessesRef.current = successes
          wizardConnectPollNextAtRef.current = successes >= 3
            ? Date.now() + Math.min(4000 * 2 ** (successes - 2), 20000)
            : 0
          return
        }
        wizardConnectPollSuccessesRef.current = 0
        const fails = wizardConnectPollFailsRef.current + 1
        wizardConnectPollFailsRef.current = fails
        wizardConnectPollNextAtRef.current = Date.now() + Math.min(4000 * 2 ** (fails - 1), 60000)
        if (fails >= 3) setWizardConnectPollStalled(true)
      })
    }
    wizardConnectPollRef.current = setInterval(wizardConnectTick, 4000)
    const onWizardConnectVisible = () => { if (!active) return; if (!document.hidden) wizardConnectTick(true) }
    document.addEventListener('visibilitychange', onWizardConnectVisible)
    window.addEventListener('focus', onWizardConnectVisible)
    return () => {
      active = false
      if (connectTimeout) clearTimeout(connectTimeout)
      if (wizardConnectPollRef.current) {
        clearInterval(wizardConnectPollRef.current)
        wizardConnectPollRef.current = null
      }
      document.removeEventListener('visibilitychange', onWizardConnectVisible)
      window.removeEventListener('focus', onWizardConnectVisible)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [wizardStep, welcomeMode, authed, serverHarnessConnected, isBuildFork])
  // #3428/#2937 (lane B3, review cycle 8 item 5): the stall flag was reset ONLY
  // inside the poll effect's setup, which early-returns when `wizardStep !== 4`.
  // Leaving step 4 after a stall therefore kept the flag set, and re-entering
  // committed ONE paint frame with the live region already containing the
  // message (not announced — the a11y reason the region is mounted up front)
  // and the body rendering the softened clause the poll was about to retract.
  // Clear it where the step is LEFT, so re-entry starts from the not-stalled
  // state and the frame cannot render a withdrawn promise.
  React.useEffect(() => {
    if (wizardStep !== 4) setWizardConnectPollStalled(false)
  }, [wizardStep])
  // #2361 review-r3 (P2-2): wizardPaused must not out-live a real connection —
  // connect → Back → Skip must still show 'connected', not 'paused'.
  // #3428/#2937: the declared-before-use ordering #2621's TDZ fix required is
  // gone with connectedOnceRef — `effectivelyPaused` now reads the projection
  // only, so there is no ref to hoist.
  // #14907 wave 3: a hung read is ABANDONED after this long, so it cannot hold the
  // poll's in-flight slot (the step-4 poll uses the same bound). Declared here, above
  // the effect, because the effect's DEP ARRAY is evaluated during render — a const
  // declared below it would be in its TDZ (#2426/#3728).
  const HARNESS_POLL_SETTLE_MS = 15000
  // A stable selection key, so a new pick restarts the bounded window without the
  // effect depending on the array identity.
  const wizardHarnessesKey = wizardHarnesses.join(',')
  // #14907: the harness page's LIVE evidence. The value the page shows can arrive
  // WHILE the user is on this page (they just pasted the prompt into their agent),
  // and the reader is the PICKER itself: `harnessConnectionEvidence(onboarding, …)`
  // draws the evidence tick on every family and surface row, ticked or not — so
  // without a poll the tick would only ever appear after some unrelated refresh.
  // The status strip and block 4 read the same projection once a leaf is picked.
  // (The rationale here used to describe a deleted Organization-wide
  // `serverHarnessConnected` line; that line is gone, the poll is not.)
  // A separate effect from the done step's poll: that one owns a stall NOTICE for a
  // standing promise, which this page does not make. Its lifetime contract (in-flight
  // guard, backoff, cap) is shared — see below.

  // ⛔ #14907 wave 3 (code-review P2, fifth + sixth rounds): this poll is BOUNDED,
  // and its lifetime is the step-4 poll's contract — because neither a "stop when
  // everything is seen" nor a "stop on the Organization-wide edge" terminator is
  // correct here:
  //   * the org-wide edge left the strip frozen for a SECOND ticked harness in any
  //     org that already carries `harness-connected` (every returning org);
  //   * "every recorder leaf has evidence" is UNSATISFIABLE — `install_probe_<h>`
  //     is registered only for claude and pi (`hosted_api.py`), so a ticked cursor /
  //     codex / codexDesktop can only be seen by a real capture receipt most users
  //     never produce — and it also silenced the picker's ticks for the whole visit
  //     in the page's INITIAL state, where nothing is picked yet.
  // So the effect runs whenever the picker is on screen, and its lifetime is BOUNDED
  // by the contract in `wizardPoll.js`: at most `HARNESS_POLL.max` reads, a growing
  // gap between them, one read in flight at a time, and a SETTLE BOUND so a `fetch`
  // that never answers cannot freeze the guard (the step-4 poll learned the same
  // lesson: "a rejection must clear the in-flight guard, not freeze the poll"). The
  // schedule's behaviour — "≤ N reads, then silence, even when a read hangs" — is
  // unit-tested on a fake clock in wizardPoll.test.js rather than asserted as source
  // text, which is how the previous round's cap sat behind the in-flight guard with
  // every pin green.
  // A new PICK restarts the window (`wizardHarnessesKey` is a dep), so the strip a
  // just-ticked harness mounts reads a projection at most one gap old instead of one
  // up to the whole window old.
  React.useEffect(() => {
    if (!(welcomeMode && authed) || wizardStep !== 2 || isBuildFork || capNotice) return
    const poller = makeBoundedPoller()
    let active = true
    let handle = null
    let settleTimer = null
    const wizardHarnessPageTick = () => {
      if (!active || document.hidden) return
      if (poller.exhausted) { if (handle) { clearInterval(handle); handle = null } return }
      if (!poller.tryStart(Date.now())) return
      settleTimer = setTimeout(() => poller.settle(), HARNESS_POLL_SETTLE_MS)
      Promise.resolve(refreshOnboarding())
        .catch(() => {})
        .finally(() => { if (settleTimer) { clearTimeout(settleTimer); settleTimer = null } poller.settle() })
    }
    wizardHarnessPageTick()
    handle = setInterval(wizardHarnessPageTick, 5000)
    return () => {
      active = false
      if (handle) clearInterval(handle)
      if (settleTimer) clearTimeout(settleTimer)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [wizardStep, welcomeMode, authed, isBuildFork, capNotice, wizardHarnessesKey])

  const [wizardStepAnnounce, setWizardStepAnnounce] = React.useState('')

  // #14907 stage 6: the fork answer is changeable while setup is unfinished.
  // The predicate is pure and fail-closed (`wizardFlow.js::forkAnswerChangeable`)
  // and it mirrors the SERVER's gate (`state.py::write_fork` accepts a change
  // only while the OnboardingState node is `active`), so the card never offers a
  // change the server would refuse. Declared here beside `wizardFork` because the
  // fork card renders both, and a later declaration would be a TDZ hazard for any
  // effect that reads it (#3728).
  const forkChangeable = forkAnswerChangeable(onboarding)

  // #14907 (HOISTED, was ~6,800 lines below): whether the connect step actually
  // OFFERED the harness picker. Two paths reach later steps without one — the
  // 'unsure' fork answer (handleWizardFork advances straight past step 2) and
  // the capped owner/admin re-entry (capNotice replaces the chooser with the
  // mint-cap remedy) — and neither may present the untouched default as a user
  // choice. It moves up here because the done step's <h1> names the harness,
  // and a label input read in the announcement effect BODY must also be a legal
  // DEP (#3728/#2426: a later-declared const in a deps array is the TDZ
  // white-screen). `capNotice` and `wizardHarness` are both declared above.
  // ⛔ #14918 review cycle 5: this proxied "the connect step offered a picker"
  // with `wizardFork === 'self'`, but the picker's own gate is `!isBuildFork &&
  // !capNotice` — and `handleWizardFork('unsure')` LANDS ON THE DONE STEP
  // (index 4, `setWizardStep(4)`) and never sets `wizardFork`. That page's own
  // "← Go back to the setup steps" control calls `setWizardStep(2)`, which
  // reaches the PICKER with `wizardFork` still `''` — so a user who took the
  // unsure fork, went back and picked a harness arrived at the done page with
  // the pick DENIED: the heading degraded to "Finish connecting" and the body
  // read "We haven't seen your agent call Tortoise yet" after they had named it.
  // Gate on the fact being claimed — a harness was ACTUALLY picked, and the arm
  // that offers the picker is the one rendering — so the "never name a harness
  // the branch did not offer" guarantee still holds: no picker, no
  // `wizardHarness`, no name.
  const harnessPickEstablished = !isBuildFork && !capNotice && !!wizardHarness
  // #14907 wave 3: is EVERY ticked leaf key-less for its MCP connection? Two
  // readers — the connect step's lede and its advance label — and both must read
  // the WHOLE set: with Claude Web ticked first and Cursor second, the PRIMARY
  // pick alone told the user "no API key is needed" above a group that opens with
  // "Get your API key" (code-review P2). Declared once, here, so the two cannot
  // drift. #16016: the predicate moved to harnesses.js (`allMcpKeyless`) because
  // an OAuth-FIRST leaf is keyless for the connection while its local lane is
  // not; the ANSWER is still one value read by both.
  const allOauthConnectors = wizardHarnesses.length > 0
    && wizardHarnesses.every((h) => HARNESS_OAUTH.includes(h))
  const allKeyless = allMcpKeyless(wizardHarnesses)
  // ⛔ #14907 WAVE 3: `doneHarnessName` and `doneHarnessHeadingName` lived here.
  // Both named a harness ON THE LAST PAGE (its body and its not-connected <h1>),
  // and both are deleted with that arm: the page names no harness at all now —
  // DECISION 13 records why ("the done step no longer names a harness, which
  // removes the 'which one?' question there", settled by multi-select). The
  // remaining readers of a per-harness NAME are the harness step's own status
  // strip, which derives it from the leaf it is rendering.

  // #2323 (Option B): name-first first-run — an org exists once the wizard
  // provisioned it (welcomeTeamReady) or the account already held one
  // (re-entry / invite-held paths). Drives the welcome exit gate + heading.
  // #3728: HOISTED above the step-announcement effect (with `teams`, further
  // up) so it can be a DEP. It used to be declared ~5,400 lines below, which
  // left it readable only in the effect BODY: an invite accept or a late
  // `loadTeams` landing while the user sat on step 0 flipped the <h1> to the
  // organisation variant while the sr-only region kept announcing the
  // create-your-organisation label, with no other dep changing to re-run it.
  const welcomeHasOrg = welcomeTeamReady || (Array.isArray(teams) && teams.length > 0)

  // #2361 review-r2 (a11y P1): announce + move focus on wizard step change.
  // Step 1 (org input) is the one step whose child control autofocuses, so the
  // container skips focus only while no org exists yet; later steps carry no
  // autofocus target and the container takes focus.
  React.useEffect(() => {
    if (!(welcomeMode && authed)) return
    if (LEGACY_WIZARD_ARCHIVED) return  // A0 rollback owns its own steps (#2361 r3 P3-7)
    // review cycle 5 (item 4): `isBuildFork` is derived ABOVE this effect and
    // IS a dep (see the dep list), so an `onboarding.fork` flip to 'build' while
    // the user sits on step 3 re-runs the announcement with the SAME arm the
    // <h1> just rendered. It used to be body-only (a later-declared const in a
    // deps array is the #2426 TDZ white-screen), which let the two disagree.
    // #3513: the count AND the label are one derivation (`wizardStepAnnouncement`
    // composes `wizardStageLabel` with the count from WIZARD_STEPS). Before
    // this the count was a bare "of 4" literal, so inserting a step made
    // screen readers announce four steps while sighted users saw five. The
    // label still comes from the SAME derivation the visible <h1> uses, so the
    // two cannot drift (the #2361/#2912 rule this effect already depended on).
    setWizardStepAnnounce(wizardStepAnnouncement(wizardStep, { hasOrg: welcomeHasOrg, paused: effectivelyPaused, connected: serverHarnessConnected, buildFork: isBuildFork }))
    if (!wizardFocusInit.current) {
      wizardFocusInit.current = true
      // #3728 review (P2): seed the last-announced step HERE. The init run
      // returns before the assignment below, so without this the FIRST dep
      // change after mount always looks like a step change — and a membership
      // flip on step 0 (the #3728 scenario) then moved focus to the wizard
      // container, which is exactly what the r4 guard exists to prevent.
      lastWizardStepRef.current = wizardStep
      return
    }
    // #2361 review-r4 (P3): focus ONLY on step changes — toggling the paste
    // disclosure (wizardShowPaste) must not yank focus from the control the
    // user just activated, and neither must an invite accept: `welcomeHasOrg`
    // IS a dep (#3728) so accepting an invite DOES re-run this effect, and the
    // stepChanged guard below adds NO focus move on a non-step-change re-run.
    // What happens to focus when the activated control UNMOUNTS (the invite row
    // is removed) is a DOM outcome this guard cannot govern — see the RESIDUAL
    // note in wizardRenderedEnds.test.js.
    const stepChanged = lastWizardStepRef.current !== wizardStep
    lastWizardStepRef.current = wizardStep
    if (!stepChanged) return
    // Skip container focus only when a child control autofocuses on mount:
    // step 1 org input (no org yet). The paste escape is auto-rendered now
    // (no disclosure toggle) so no autofocus guard is needed for it.
    if (wizardStep === 0 && !welcomeHasOrg) return
    if (wizardCardRef.current) wizardCardRef.current.focus()
    // eslint-disable-next-line react-hooks/exhaustive-deps
    // #2912 (PR-gate follow-up): `effectivelyPaused` (declared above this
    // effect, so no TDZ) must be a dep. It also depends on
    // `serverHarnessConnected`, which the step-3 landing refresh flips —
    // without it the announcement keeps saying "Setup paused…" while the <h1>
    // and body have already flipped to "You're all set", re-creating the
    // h1/announcement disagreement the shared helper exists to prevent.
    // #3428/#2937 (lane B3): `serverHarnessConnected` must ALSO be a dep now.
    // `effectivelyPaused` is `wizardPaused && !serverHarnessConnected`, so it
    // only tracks the projection while `wizardPaused` is true — a user who did
    // NOT skip can have the connection land (the step-3 landing refresh) with
    // `effectivelyPaused` unchanged, which would leave the announcement saying
    // "Not connected yet" beneath a <h1> that had already flipped to "You're
    // all set": the same disagreement this dep list exists to prevent.
    // #3728: `welcomeHasOrg` must be a dep for the same reason. It is one of
    // the label inputs (`hasOrg:`), and it is now declared ABOVE this effect
    // (with `teams`), so listing it is legal. Without it a flag flip at step 0
    // re-rendered the <h1> to the organisation variant while the sr-only region
    // kept the create-your-organisation label until some unrelated dep moved.
    // ⛔ #14907 WAVE 3 dropped `doneHarnessHeadingName` from this dep list with
    // the label arm it fed: the last page's <h1> is one string in every
    // self-fork state now (the success screen), and the build fork's arm reads
    // `buildFork` — already a dep. Listing a removed input here was the #3728
    // hazard in reverse: a dep nothing reads.
  }, [wizardStep, welcomeMode, authed, wizardPaused, effectivelyPaused, serverHarnessConnected, isBuildFork, welcomeHasOrg])
  // ⛔ #2426 e2e catch (P0): `wizardShowPaste` is declared LATER in
  // this giant component — a hook dep array evaluates eagerly DURING render, so
  // listing it here would throw "Cannot access … before initialization" on
  // every authenticated render and blank the whole dashboard on main
  // (introduced when 38498ab4 added it and welcomeHasOrg to this effect's deps;
  // #3728 hoisted welcomeHasOrg above, so THAT identifier is a dep now). The
  // effect BODY is a closure that runs post-render (safe to read them there).
  // Semantics of dropping wizardShowPaste: toggling the paste disclosure on the
  // SAME step now does not re-run the effect, which is exactly the "must not
  // yank focus on disclosure toggle" intent — the stepChanged guard no-ops it.
  const [onboardingComplete, setOnboardingComplete] = React.useState(false)
  const [welcomeOriented, setWelcomeOriented] = React.useState(false)
  const [wizardSubject, setWizardSubject] = React.useState('')
  const [copiedStep, setCopiedStep] = React.useState('')
  async function wizardCopyStep(text) {
    // #2935: the `try` here used to be decorative — the rejection is async, so
    // 'Copied ✓' showed over an unchanged clipboard. Only a resolved write is a
    // copy; a refused one claims nothing.
    if (!(await copyText(text))) {
      // #2935 (review P2): a refusal must not be SILENT either — returning
      // early left the button unchanged and nothing to see. It says what
      // happened, and clears on its own.
      setCopiedStep(copyFailedKey(text))
      // Conditional clear: an unconditional '' would wipe a LATER, sticky
      // success (see the same fix in wizardCopy).
      setTimeout(() => { if (mountedRef.current) setCopiedStep((c) => (c === copyFailedKey(text) ? '' : c)) }, 4000)
      return
    }
    setCopiedStep(text)
    // #2935 (review 3): conditional — an unconditional '' here let a success on
    // one row erase a FAILURE that arrived on another row inside the 1.6s, which
    // re-silences exactly the refusal this PR made visible.
    setTimeout(() => { if (mountedRef.current) setCopiedStep((c) => (c === text ? '' : c)) }, 1600)  // review: mounted-guard the flash timer (setState after unmount)
  }
  const [wizardProject, setWizardProject] = React.useState('')
  const mountedRef = React.useRef(true)  // review: flash-timer guard — flipped false on unmount so late setState is skipped
  React.useEffect(() => () => { mountedRef.current = false; stopGithubPoll && stopGithubPoll(); stopBoundedPoll(indexPollRef); stopBoundedPoll(docsPollRef) }, [])  // unmount cleanup

  // #1147/#3874: the tier-cap notices now live in keyAllowance.js — the
  // number comes from the server's 402 detail, else from /v1/team's
  // max_api_keys (exposed by #3874). The old local implementations fell back
  // to a hardcoded '2', which could declare a limit the server never
  // enforced. The pre-cap allowance line (allowanceLine) renders the same
  // server field BEFORE the cap is reached, so the allowance is visible
  // ahead of the refusal instead of only at it.

  // #1147: shared mint — POST /v1/team/keys and return the plaintext key.
  // `name` (optional) is the key label — sent only when non-empty.
  // #2426: optional `expiresInDays` (1-366) rides the body as expires_in
  // (never the expires_at param — the dashboard path is days-only); null /
  // undefined = No expiration (Never) → the body stays the legacy shape so
  // the byte-identical pre-#2426 response (no expires_at key) is preserved.
  // Returns the full response OBJECT {id, key, key_prefix, created_at, name,
  // expires_at?} — callers read .key for the shown-once plaintext and
  // .expires_at (when present) for the expiry echo.
  async function mintKey(activeKey, name, expiresInDays, writeTo, readMode, readGraphIds, matrixPayload = null) {
    // #2167 rule 4: session-mode durable-key CREATE (shared by createKey +
    // #2211's wizardMintDurableKey — #4355 moved rotate OFF this path, onto
    // the cap-neutral POST /v1/team/keys/{id}/rotate) rides the
    // session JWT + pins ?org_id=<selected> (multi-membership correctness —
    // server honors it membership-checked with a suspension 403, zero server
    // changes) and NEVER merges a key-preference header (a held key must not
    // shadow the session). #2246 (ADR-010): every mintKey call site passes ''
    // for activeKey — no key-mode/claim caller exists (that surface never
    // calls api()); the activeKey param is vestigial (kept for signature
    // stability).
    const q = (sessionTokenRef.current && currentOrgId) ? `?org_id=${encodeURIComponent(currentOrgId)}` : ''
    const payload = {}
    if (name) payload.name = name
    if (expiresInDays != null && !Number.isNaN(expiresInDays)) payload.expires_in = expiresInDays
    Object.assign(
      payload,
      matrixPayload && typeof matrixPayload === 'object'
        ? matrixPayload
        : keyMintPayload(writeTo, readMode, readGraphIds),
    )
    const k = await api(`/v1/team/keys${q}`, {
      method: 'POST',
      // #3501/#4054: session-only. The proxy resolves the `__Host-session`
      // cookie server-side; the browser never builds an Authorization header
      // (the pre-#3501 `Authorization: Bearer <key>` fallback is removed — the
      // browser holds no key in every reachable state, ADR-010).
      headers: { 'Content-Type': 'application/json' },
      useSession: true,  // retained no-op — the proxy is the authenticator
      body: JSON.stringify(payload),
    })
    return k
  }
  // #1082 (PR1): claim-card state — paste tt_ key → OAuth → POST /v1/claim.
  const [claimKey, setClaimKey] = React.useState(() => {
    try { return sessionStorage.getItem(CLAIM_KEY_STORAGE) || '' } catch { return '' }
  })
  const [claimBusy, setClaimBusy] = React.useState(false)
  const [claimError, setClaimError] = React.useState('')
  // #1148-ux review: email+password claim (third identity option)
  const [claimShowEmail, setClaimShowEmail] = React.useState(false)
  const [claimEmail, setClaimEmail] = React.useState('')
  const [claimPassword, setClaimPassword] = React.useState('')

  // #1148: dashboard API-login toggle state (claimed teams). The flag rides
  // the /v1/team response (dashboard_key_login, default true). Toggle is
  // owner-only + session-authed server-side (PATCH /v1/team/dashboard-login);
  // optimistic local update, revert on error.
  const [toggleBusy, setToggleBusy] = React.useState(false)
  const [toggleError, setToggleError] = React.useState('')
  async function toggleDashboardKeyLogin() {
    if (!team || toggleBusy) return
    setToggleBusy(true)
    setToggleError('')
    const next = team.dashboard_key_login === false
    const prev = team
    try {
      // Optimistic flip; the server returns the authoritative team row.
      setTeam({ ...team, dashboard_key_login: next })
      // P3-3 (review): session-authed ONLY — never the raw API key (the key
      // is the very credential being disabled; self-lockout hazard).
      if (!sessionTokenRef.current) {
        setTeam(prev)
        setToggleError('Sign in with your Tortoise account to change this setting.')
        return
      }
      const res = await fetch(`${API_BASE}/v1/team/dashboard-login`, {
        method: 'PATCH',
        // #3501: same-origin proxy; the session cookie is the credential.
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled: next }),
      })
      if (res.ok) {
        const t = await res.json()
        // P2 (review): MERGE, don't replace — the PATCH returns only
        // {org_id, dashboard_key_login}; a full replace would wipe
        // tier/points/anon/checkout_price_id until reload.
        if (t && t.org_id) setTeam((prev) => ({ ...prev, ...t }))
      } else {
        let msg = `Couldn't update (HTTP ${res.status}).`
        try {
          const b = await res.json()
          msg = apiErrorText(res.status, b) || msg
        } catch { /* non-JSON body */ }
        setTeam(prev)
        setToggleError(msg)
      }
    } catch (e) {
      setTeam(prev)
      setToggleError((e && e.message) || `Couldn't update — try again.`)
    } finally {
      setToggleBusy(false)
    }
  }

  const [initialMapRoute] = React.useState(() => resolveInitialMapRoute(initialHash))
  const [initialNav] = React.useState(() => {
    const h = initialHash
    const section = resolveSectionHash(h)
    if (section) return { tab: section.tab, settingsSection: 'integrations', sectionId: section.sectionId }
    if (hostedConnectorReturn && hostedOAuthReturnCtx?.surface !== 'wizard') {
      return { tab: 'settings', settingsSection: 'integrations' }
    }
    const resolved = resolveDashboardHash(h)
    if (resolved) return resolved
    if (initialMapRoute) return { tab: 'map', mapRoute: initialMapRoute }
    return { tab: 'overview' }
  })
  const [tab, setRawTab] = React.useState(initialNav.tab || 'overview')
  const [accessSubTab, setAccessSubTab] = React.useState(initialNav.accessSubTab || 'graphs')
  const [settingsSection, setSettingsSection] = React.useState(initialNav.settingsSection || 'integrations')
  const [profileSection, setProfileSection] = React.useState(initialNav.profileSection || 'login')
  const [mapRoute, setMapRoute] = React.useState(() => (
    initialNav.mapRoute
      ? initialNav.mapRoute
      : initialNav.knowledgeSources
        ? { kind: 'sources', id: null }
        : initialMapRoute
  ))
  const mapRouteRef = React.useRef(mapRoute)
  React.useEffect(() => { mapRouteRef.current = mapRoute }, [mapRoute])
  const fromHistoryPopRef = React.useRef(false)
  const setTab = React.useCallback((nextTab, opts = {}) => {
    fromHistoryPopRef.current = false
    const norm = normalizeNavTarget(nextTab, opts)
    if (!norm) {
      setRawTab(nextTab)
      return
    }
    setRawTab(norm.tab)
    if (norm.tab === 'access' && norm.accessSubTab) {
      setAccessSubTab(norm.accessSubTab)
    }
    if (norm.tab === 'settings' && norm.settingsSection) {
      setSettingsSection(norm.settingsSection)
    }
    if (norm.tab === 'profile' && norm.profileSection) {
      setProfileSection(norm.profileSection)
      if (norm.profileSection === 'agents') {
        deepLinkRef.current = { tab: 'profile', sectionId: PROFILE_AGENTS_SECTION_ID }
        setDeepLinkTick((n) => n + 1)
      }
    }
    if (norm.tab === 'map' && norm.knowledgeSources) {
      setMapRoute({ kind: 'sources', id: null })
      deepLinkRef.current = { tab: 'map', sectionId: KNOWLEDGE_SOURCES_SECTION_ID }
      setDeepLinkTick((n) => n + 1)
    } else if (norm.tab === 'map' && opts.mapRoute) {
      setMapRoute(opts.mapRoute)
      if (deepLinkRef.current && deepLinkRef.current.tab === 'map') {
        deepLinkRef.current = null
      }
    }
  }, [])
  // #3890: the section a deep link is waiting to focus, seeded from the
  // landing hash so a new-tab deep link focuses too (the effect below runs
  // once the section's tab has rendered).
  const deepLinkRef = React.useRef(
    initialNav.sectionId
      ? { tab: initialNav.tab, sectionId: initialNav.sectionId }
      : resolveSectionHash(initialHash),
  )
  // #3890: a re-run trigger for the focus effect. A hash change that targets
  // the tab we are ALREADY on does not change `tab`, so state alone would
  // never re-run the effect (address-bar paste / forward-nav onto the section).
  const [deepLinkTick, setDeepLinkTick] = React.useState(0)
  const settingsGithubCounterRef = React.useRef(initialNav.sectionId === 'settings-github-heading' ? 1 : 0)
  const [settingsGithubSeq, setSettingsGithubSeq] = React.useState(
    () => settingsGithubCounterRef.current,
  )
  const handleConsumeGithubSeq = React.useCallback((seq) => {
    setSettingsGithubSeq((cur) => (cur === seq ? 0 : cur))
  }, [])
  const handleSourcesRendered = React.useCallback(() => {
    if (deepLinkRef.current && deepLinkRef.current.tab === 'map') {
      setDeepLinkTick((n) => n + 1)
    }
  }, [])
  const handleGithubPanelRendered = React.useCallback(() => {
    if (deepLinkRef.current && deepLinkRef.current.sectionId === 'settings-github-heading') {
      setDeepLinkTick((n) => n + 1)
    }
  }, [])
  // #2509 / #17585: sync tab + sub-section state → canonical URL hash.
  const tabSyncRef = React.useRef(false)
  const programmaticTabChangeRef = React.useRef(false)
  const popProcessingRef = React.useRef(false)
  React.useEffect(() => {
    const fromHistoryPop = fromHistoryPopRef.current
    fromHistoryPopRef.current = false
    if (!tabSyncRef.current) { tabSyncRef.current = true; return }
    if (fromHistoryPop) return
    const hash = tab === 'map' && mapRoute
      ? buildMapHash(mapRoute)
      : buildDashboardHash({
          tab,
          accessSubTab,
          settingsSection,
          profileSection,
          knowledgeSources: tab === 'map' && mapRoute?.kind === 'sources',
        })
    if (window.location.hash !== hash) {
      if (tab === 'map' && parseMapHash(window.location.hash)) return
      const section = resolveSectionHash(window.location.hash)
      if (section && section.tab === tab) return
      const currentAnchor = resolveDashboardHash(window.location.hash)
      if (currentAnchor && currentAnchor.sectionId && !currentAnchor.legacy && currentAnchor.tab === tab) return
      if (
        currentAnchor
        && !currentAnchor.legacy
        && currentAnchor.tab === tab
        && tab !== 'map'
        && (tab !== 'access' || (currentAnchor.accessSubTab || 'graphs') === (accessSubTab || 'graphs'))
        && (tab !== 'settings' || (currentAnchor.settingsSection || 'integrations') === (settingsSection || 'integrations'))
        && (tab !== 'profile' || (currentAnchor.profileSection || 'login') === (profileSection || 'login'))
      ) {
        return
      }
      // pushState does NOT fire hashchange/popstate, so never arm
      // programmaticTabChangeRef here (would swallow the next real hashchange).
      window.history.pushState({ tab, accessSubTab, settingsSection, profileSection }, '', hash)
    }
  }, [tab, accessSubTab, settingsSection, profileSection, mapRoute])
  // #2509 / #17585: sync URL hash → canonical tab & sub-section on back/forward
  // or address-bar edits, including legacy redirects (#/billing, #/keys,
  // #/graphs, #/members, #/settings/sessions, #/settings/uploads).
  React.useEffect(() => {
    function onHashChange() {
      if (popProcessingRef.current) return
      popProcessingRef.current = true
      setTimeout(() => { popProcessingRef.current = false }, 0)
      fromHistoryPopRef.current = true
      const h = window.location.hash
      if (h !== SETUP_HASH) setWelcomeMode(false)
      const section = resolveSectionHash(h)
      if (section) {
        programmaticTabChangeRef.current = false
        setWelcomeMode(false)
        deepLinkRef.current = section
        setRawTab(section.tab)
        if (section.tab === 'settings') setSettingsSection('integrations')
        if (section.sectionId === 'settings-github-heading') {
          settingsGithubCounterRef.current += 1
          setSettingsGithubSeq(settingsGithubCounterRef.current)
        }
        setDeepLinkTick((n) => n + 1)
        setSelectedSessionId(null)
        setSessionDetail(null)
        return
      }
      if (h === SETUP_HASH) {
        programmaticTabChangeRef.current = false
        setWelcomeMode(true)
        return
      }
      const nextMapRoute = parseMapHash(h)
      if (nextMapRoute) {
        programmaticTabChangeRef.current = false
        setWelcomeMode(false)
        setMapRoute(nextMapRoute)
        setRawTab('map')
        if (nextMapRoute.kind === 'sources') {
          deepLinkRef.current = { tab: 'map', sectionId: KNOWLEDGE_SOURCES_SECTION_ID }
          setDeepLinkTick((n) => n + 1)
        }
        setSelectedSessionId(null)
        setSessionDetail(null)
        return
      }
      const resolvedEarlyAnchor = resolveDashboardHash(h)
      if (resolvedEarlyAnchor && resolvedEarlyAnchor.sectionId) {
        programmaticTabChangeRef.current = false
        setWelcomeMode(false)
        setRawTab(resolvedEarlyAnchor.tab)
        if (resolvedEarlyAnchor.accessSubTab) setAccessSubTab(resolvedEarlyAnchor.accessSubTab)
        if (resolvedEarlyAnchor.settingsSection) setSettingsSection(resolvedEarlyAnchor.settingsSection)
        if (resolvedEarlyAnchor.profileSection) setProfileSection(resolvedEarlyAnchor.profileSection)
        if (resolvedEarlyAnchor.mapRoute) {
          setMapRoute(resolvedEarlyAnchor.mapRoute)
        } else if (resolvedEarlyAnchor.knowledgeSources) {
          setMapRoute({ kind: 'sources', id: null })
        }
        deepLinkRef.current = { tab: resolvedEarlyAnchor.tab, sectionId: resolvedEarlyAnchor.sectionId }
        if (resolvedEarlyAnchor.sectionId === 'settings-github-heading') {
          settingsGithubCounterRef.current += 1
          setSettingsGithubSeq(settingsGithubCounterRef.current)
        }
        setDeepLinkTick((n) => n + 1)
        setSelectedSessionId(null)
        setSessionDetail(null)
        if (resolvedEarlyAnchor.legacy) {
          const canonical = buildDashboardHash(resolvedEarlyAnchor)
          if (window.location.hash !== canonical) {
            window.history.replaceState({ tab: resolvedEarlyAnchor.tab }, '', canonical)
          }
        }
        return
      }
      if (programmaticTabChangeRef.current) {
        programmaticTabChangeRef.current = false
        return
      }
      const resolved = resolveDashboardHash(h)
      if (resolved) {
        setWelcomeMode(false)
        setRawTab(resolved.tab)
        if (resolved.accessSubTab) setAccessSubTab(resolved.accessSubTab)
        if (resolved.settingsSection) setSettingsSection(resolved.settingsSection)
        if (resolved.profileSection) setProfileSection(resolved.profileSection)
        if (resolved.mapRoute) {
          setMapRoute(resolved.mapRoute)
        } else if (resolved.knowledgeSources) {
          setMapRoute({ kind: 'sources', id: null })
        }
        if (resolved.sectionId) {
          deepLinkRef.current = { tab: resolved.tab, sectionId: resolved.sectionId }
          setDeepLinkTick((n) => n + 1)
        }
        setSelectedSessionId(null)
        setSessionDetail(null)
        if (resolved.legacy) {
          const canonical = buildDashboardHash(resolved)
          if (window.location.hash !== canonical) {
            // replaceState does NOT fire popstate/hashchange, so never set
            // programmaticTabChangeRef here (would swallow the next Back nav).
            window.history.replaceState({ tab: resolved.tab }, '', canonical)
          }
        }
        return
      }
      if (!h.startsWith('#/') && h.length > 0) {
        return
      }
      setWelcomeMode(false)
      setRawTab('overview')
      if (window.location.hash !== '#/overview') {
        window.history.replaceState({ tab: 'overview' }, '', '#/overview')
      }
    }
    window.addEventListener('popstate', onHashChange)
    window.addEventListener('hashchange', onHashChange)
    return () => {
      window.removeEventListener('popstate', onHashChange)
      window.removeEventListener('hashchange', onHashChange)
    }
  }, [])
  const [authMode, setAuthMode] = React.useState('session') // 'session' | 'apikey'
  const githubDisconnectArmed = tab === 'settings' && settingsSection === 'integrations' && !!team
    && githubDisconnect.open
  // #9170 review P1: TWO questions, not one. `DeleteAccountSection` renders its
  // OWNER and its dialog in the same component (`accountDeletion.js`: the
  // `Delete account` button, then `open ? <backdrop> : null`), so the card's
  // render gate must NOT read the open-bit: the only setter of
  // `deleteAccountOpen = true` is a prop of the very component that would then
  // not render — a closed circle that lost the Profile tab's whole delete-account
  // home (heading, warning copy and the only opener) with the dialog
  // un-containerable because it could never mount.
  //
  // The GATE answers "may this card exist here" (the tab/auth/identity chain) and
  // is what the JSX renders from. The FLAG answers "is the dialog open" for the
  // inert effect below — it adds the open-bit so the effect still cleans up on
  // close, while its other four conditions keep it keyed on the gate's flips too
  // (see the page-wide-lockout note above).
  const deleteAccountGate = tab === 'profile' && authMode === 'session'
    && !!identityInv && !identityInv.unsupported
  const deleteAccountArmed = deleteAccountGate && deleteAccountOpen
  React.useEffect(() => {
    if (!githubDisconnectArmed || typeof document === 'undefined') return undefined
    const el = githubDisconnectDialogRef.current
    if (!el) return undefined
    const release = applyBackgroundInert(el, document)
    githubDisconnectInertRef.current = release
    if (typeof el.focus === 'function'
      && !(el.contains && el.contains(document.activeElement))) el.focus()
    return () => { githubDisconnectInertRef.current = null; release() }
  }, [githubDisconnectArmed])
  React.useEffect(() => {
    if (!deleteAccountArmed || typeof document === 'undefined') return undefined
    const el = deleteAccountDialogRef.current
    if (!el) return undefined
    const release = applyBackgroundInert(el, document)
    deleteAccountInertRef.current = release
    if (typeof el.focus === 'function'
      && !(el.contains && el.contains(document.activeElement))) el.focus()
    return () => { deleteAccountInertRef.current = null; release() }
  }, [deleteAccountArmed])
  const [checking, setChecking] = React.useState(true)
  // #3890: move focus to the deep-linked section heading once its tab has
  // rendered (WCAG 2.4.3 Focus Order / 2.4.11 Focus Not Obscured). The tab
  // switch and this focus are ONE interaction — the link's href is the
  // navigation, so middle-click, new-tab and link announcement all work.
  //
  // `checking` / `authed` / `welcomeMode` / `team` are deps, not just `tab`:
  // on a COLD load (new tab / middle-click / shared URL) the app is still
  // checking the session and fetching the team, so the Settings tab — and this
  // heading — is not mounted yet on the first commit. The pending route must
  // survive that miss and retry once the content mounts; focusDeepLinkTarget
  // reports whether it landed, and the route is cleared ONLY on success (or
  // abandoned when the user navigates to a different tab first). Declared
  // below `checking` because a deps array is evaluated eagerly during render
  // (the #2709 TDZ class — `tdzDepsTripwire.test.js` guards it).
  const lateModalBlockingDeepLinkRef = React.useRef(false)
  const modalBlockingDeepLink = Boolean(
    exportDialog.open || reauthOpen || keyModalOpen || githubDisconnectArmed || deleteAccountArmed,
  )
  const modalBlockingDeepLinkRef = React.useRef(modalBlockingDeepLink)
  modalBlockingDeepLinkRef.current = modalBlockingDeepLink
  React.useEffect(() => {
    if (!modalBlockingDeepLink && !lateModalBlockingDeepLinkRef.current && deepLinkRef.current) {
      setDeepLinkTick((n) => n + 1)
    }
  }, [modalBlockingDeepLink])
  React.useEffect(() => {
    const route = deepLinkRef.current
    if (!route) return
    if (route.tab !== tab) { deepLinkRef.current = null; return }
    if (modalBlockingDeepLinkRef.current || lateModalBlockingDeepLinkRef.current) return
    if (focusDeepLinkTarget(document, route.sectionId)) deepLinkRef.current = null
    else if (
      route.sectionId === 'settings-github-heading'
      && focusDeepLinkTarget(document, 'settings-github-unavailable-heading')
    ) deepLinkRef.current = null
  }, [tab, team, checking, authed, welcomeMode, deepLinkTick])
  const sessionTokenRef = React.useRef(null)
  // #1680: the session user metadata is captured at mount for component-
  // scope reads (the seed-step prefill for returning users).
  const sessionMetaRef = React.useRef(null)
  // #3728: `teams` is declared ABOVE (next to welcomeTeamReady) so
  // `welcomeHasOrg` — derived from it — can be hoisted above the
  // step-announcement effect and listed in that effect's deps; it is NOT
  // declared here any more (see the note on the hoisted state).
  const [graphs, setGraphs] = React.useState([])
  const [currentOrgId, setCurrentOrgId] = React.useState(null)

  // #16016: remember a local opt-in across steps of this setup only. Scope
  // the render too, so a team switch cannot flash the previous team's key row.
  const [wizardLocalLanes, setWizardLocalLanes] = React.useState({})
  const wizardLocalLaneOn = (leaf) => localLaneSelected(wizardLocalLanes[leaf], leaf, currentOrgId)
  // #16016/#15764: the one OAuth-first lane-on leaf that owns the key affordance
  // when no ticked leaf needs a key. Derived once so multi-select cannot render
  // `#wizard-paste-row` twice.
  const wizardLocalLaneKeyOwner = localLaneKeyOwner(wizardHarnesses, wizardLocalLaneOn)
  React.useEffect(() => {
    setWizardLocalLanes({})
  }, [welcomeMode, authed, currentOrgId])

  // #17566 D8 attribution gating: pending status for the selected org at the
  // pre-fork point only. Never on later steps (2–4), OAuth returns or completed
  // setups. While the selected org's status is loading, main holds the pre-fork
  // area (no fork flash).
  const wizardAttributionOauthReturn =
    hostedOAuthReturnCtx?.surface === 'wizard' || Boolean(hostedConnectorReturn)
  const wizardAttributionCompleted = attributionOrgCompleted({
    onboarding,
    onboardingOrgId,
    currentOrgId: currentOrgId || '',
  })
  const {
    orgId: wizardAttributionOrgId,
    status: wizardAttributionStatus,
    markTerminal: markWizardAttributionTerminal,
  } = useWizardAttributionStatus({
    inSetup: Boolean(welcomeMode && authed),
    hasOrg: welcomeHasOrg,
    activeOrgId: currentOrgId || '',
    step: wizardStep,
    completed: wizardAttributionCompleted,
    oauthReturn: wizardAttributionOauthReturn,
    apiImpl: api,
  })
  const wizardAttributionStatusForOrg =
    wizardAttributionOrgId && wizardAttributionOrgId === currentOrgId
      ? wizardAttributionStatus
      : ''
  const wizardAttributionActive = attributionEligible({
    hasOrg: welcomeHasOrg,
    orgId: currentOrgId || '',
    statusOrgId: wizardAttributionOrgId || '',
    status: wizardAttributionStatusForOrg,
    step: wizardStep,
    completed: wizardAttributionCompleted,
    oauthReturn: wizardAttributionOauthReturn,
  })
  const wizardAttributionWaiting = attributionAwaitingStatus({
    hasOrg: welcomeHasOrg,
    orgId: currentOrgId || '',
    statusOrgId: wizardAttributionOrgId || '',
    status: wizardAttributionStatusForOrg,
    step: wizardStep,
    completed: wizardAttributionCompleted,
    oauthReturn: wizardAttributionOauthReturn,
  })
  // Completion callbacks read this at RESOLUTION time (the child's async
  // closure captured an older onDone), so navigation away or a switch can
  // never advance or rewind step 1 for a stale wizard instance.
  const wizardAttributionNavigationRef = React.useRef({})
  wizardAttributionNavigationRef.current = {
    orgId: currentOrgId || '',
    inWelcome: Boolean(welcomeMode && authed),
    step: wizardStep,
  }

  // #17566: when the D8 screen completes (Continue or Skip for now) and the
  // fork card takes over, move focus to it so the transition is announced.
  const wizardAttributionWasActiveRef = React.useRef(false)
  React.useEffect(() => {
    const was = wizardAttributionWasActiveRef.current
    wizardAttributionWasActiveRef.current = wizardAttributionActive
    if (!was || wizardAttributionActive) return
    if (!(welcomeMode && authed)) return
    if (wizardCardRef.current && typeof wizardCardRef.current.focus === 'function') {
      wizardCardRef.current.focus()
    }
  }, [wizardAttributionActive, welcomeMode, authed])

  // #1893 one-shot hydration: reconcile the persisted scope against the
  // live org repo list, exactly once per team session. Gated on the pure
  // shouldHydrate predicate (reposLoaded && onboarding && !reposLoadFailed
  // && currentOrgId && not-yet-hydrated) — never seeds the default empty
  // before the GET resolves, never prunes on a failed repos fetch, and
  // NEVER dead-paths on a null team: currentOrgId is STATE (populated by
  // the mount gate / team switcher), so the effect re-fires the moment the
  // team resolves. PER-KEY seeding: a key the user touched pre-hydration is
  // NOT seeded (their choice wins) and is persisted now; a key they did NOT
  // touch is seeded from the persisted server value — never overwritten
  // with the un-seeded default. Touch flags reset after hydration so a team
  // switch re-enables seeding for the new team.
  React.useEffect(() => {
    // #1893 (code-review P1): during a team switch, `onboarding` is
    // momentarily the PREVIOUS team's — the stale flag (set by switchTeam,
    // cleared when refreshOnboarding resolves) blocks hydration until the
    // new team's state lands, so the new team never seeds from (or persists
    // over) the old team's scope.
    if (onboardingStaleRef.current) return
    if (!shouldHydrate({ reposLoaded, onboarding, reposLoadFailed,
        currentOrgId, hydratedOrgId: hydratedOrgIdRef.current })) return
    hydratedOrgIdRef.current = currentOrgId
    if (!scopeTouchedRef.current.issues) {
      const seeded = reconcileIssuesScope(onboarding.github_issues_scope, reposList)
      setIssuesScope(seeded)
      issuesScopeRef.current = seeded  // mirror the ref (code-review P2 —
      // the touched-branch serialize must never read a STALE closure)
      issuesPersistedJsonRef.current = JSON.stringify(serializeIssuesScope(seeded))
    } else if (isScopePersistable(issuesScopeRef.current)) {
      // serialize from the ref mirror — never the effect closure (P2)
      const wire = serializeIssuesScope(issuesScopeRef.current)
      persistScope({ github_issues_scope: wire },
        () => { issuesPersistedJsonRef.current = JSON.stringify(wire) })
    }
    if (!scopeTouchedRef.current.docs) {
      const seeded = reconcileDocsScope(onboarding.github_docs_scope, reposList)
      setDocsScope(seeded)
      docsScopeRef.current = seeded  // mirror the ref (see the heal effect)
      docsPersistedJsonRef.current = JSON.stringify(serializeDocsScope(seeded))
      // code-review P2: hydration must load each seeded repo's branch
      // options — loadBranches fires only from the checkbox onChange, so
      // seeded repos would otherwise render a picker with only the
      // [default, all] options and shouldResetBranch could never heal a
      // stale persisted branch (it trusts values while no options are
      // loaded). The branchLists effect then reconciles + heals on load.
      seeded.repos.forEach((r) => loadBranches(r))
    } else if (isScopePersistable(docsScopeRef.current)) {
      const wire = serializeDocsScope(docsScopeRef.current)
      persistScope({ github_docs_scope: wire },
        () => { docsPersistedJsonRef.current = JSON.stringify(wire) })
    }
    scopeTouchedRef.current = { issues: false, docs: false }
    scopeReadyRef.current = true
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [reposLoaded, onboarding, reposList, currentOrgId, reposLoadFailed])

  // #1843 (Slice 2b): issue-analysis settings depend only on the team's
  // onboarding projection, not the repo list — a separate team-scoped guard
  // hydrates them even while repos are unloaded (or GitHub is disconnected),
  // so controls never render defaults over stored values.
  React.useEffect(() => {
    if (onboardingStaleRef.current) return
    if (!onboarding || !currentOrgId) return
    if (hydratedAnalysisOrgIdRef.current === currentOrgId) return
    hydratedAnalysisOrgIdRef.current = currentOrgId
    if (!issueAnalysisTouchedRef.current) {
      seedIssueAnalysisSettings(onboarding)
    } else {
      // A pre-hydration edit wins only for the field(s) it changed; untouched
      // fields keep the server-seeded values.
      const seeded = hydrateIssueAnalysisSettings(onboarding)
      const merged = mergeIssueAnalysisWithHydrated(
        issueAnalysisRef.current, seeded, issueAnalysisDirtyFieldsRef.current)
      const seededJson = JSON.stringify(serializeIssueAnalysisSettings(seeded))
      issueAnalysisPersistedJsonRef.current = seededJson
      issueAnalysisRequestedJsonRef.current = seededJson
      issueAnalysisRef.current = merged
      // Keep an explicit pre-hydration "Custom days" choice when the merged
      // wire is days/90 (windowChoiceFor alone would snap it to Last 90 days).
      const mergedChoice = choicePreservingCustom(merged, issueAnalysisChoiceRef.current)
      issueAnalysisChoiceRef.current = mergedChoice
      setIssueAnalysis(merged)
      setIssueAnalysisChoice(mergedChoice)
      const wire = serializeIssueAnalysisSettings(merged)
      const nextJson = JSON.stringify(wire)
      if (nextJson !== seededJson) {
        issueAnalysisRequestedJsonRef.current = nextJson
        const reqSeq = issueAnalysisRequestSeqRef.current + 1
        issueAnalysisRequestSeqRef.current = reqSeq
        const _teamAtCall = orgIdRef.current
        persistScope(wire, () => {
          if (orgIdRef.current !== _teamAtCall) return
          issueAnalysisPersistedJsonRef.current = nextJson
          if (issueAnalysisRequestSeqRef.current === reqSeq) {
            issueAnalysisRequestedJsonRef.current = nextJson
          }
        }, (e) => {
          if (orgIdRef.current !== _teamAtCall) return
          if (issueAnalysisRequestSeqRef.current !== reqSeq) return
          issueAnalysisRequestedJsonRef.current = issueAnalysisPersistedJsonRef.current
          issueAnalysisRef.current = seeded
          issueAnalysisChoiceRef.current = choicePreservingCustom(
            seeded, issueAnalysisChoiceRef.current)
          setIssueAnalysis(seeded)
          setIssueAnalysisChoice(issueAnalysisChoiceRef.current)
          setRowError('analysis',
            (e && e.message) || 'Could not update GitHub issue analysis — try again.')
        })
      }
    }
    issueAnalysisTouchedRef.current = false
    issueAnalysisDirtyFieldsRef.current = {}
    analysisReadyRef.current = true
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [onboarding, currentOrgId])

  const [accountMenuOpen, setAccountMenuOpen] = React.useState(false) // #1148-ux: account blob dropdown
  // #1877: create-team dialog state (gated-on-click upgrade UX)
  const [createTeamOpen, setCreateTeamOpen] = React.useState(false)
  const [createOrgName, setCreateOrgName] = React.useState('')
  const [createTeamBusy, setCreateTeamBusy] = React.useState(false)
  const [createTeamError, setCreateTeamError] = React.useState('')
  // #2789: the dialog has three modes — 'name' (free create, when the user is
  // under the cap), 'limit' (the one-free-org gate: Cancel · Upgrade current
  // organization · Purchase subscription for a new organization) and
  // 'purchase' (name + plan → checkout for an org that does not exist yet).
  // `createTeamLimitOrgId` is the owned free org "Upgrade current
  // organization" targets — from the client pre-check, or the server's
  // structured 402 detail.
  const [createTeamMode, setCreateTeamMode] = React.useState('name')
  const [createTeamPlan, setCreateTeamPlan] = React.useState('')
  const [createTeamLimitOrgId, setCreateTeamLimitOrgId] = React.useState('')
  // #2392 (a11y): focus-restore holder for the create-team dialog — the
  // blob trigger button is captured when '+ Create new organization' is
  // clicked (the menu item itself unmounts when the account menu closes
  // under the dialog) and refocused on every close path.
  const createTeamRestoreRef = React.useRef(null)
  // #1875: invitee-side pending invites (account-menu surface)
  const [pendingInvites, setPendingInvites] = React.useState(null)  // null = not loaded
  const [pendingInvitesBusy, setPendingInvitesBusy] = React.useState('')  // '' | invitation_id
  const accountBlobRef = React.useRef(null) // #1148-ux review P2-4/P3-1: outside-click + Escape close
  // #2392 (a11y): the blob BUTTON (not the container) — the always-mounted
  // account-menu trigger. The menu itself unmounts on close and drops focus
  // to <body>; this button is where keyboard/SR focus must return.
  const accountBlobBtnRef = React.useRef(null)
  React.useEffect(() => {
    if (!accountMenuOpen) return
    function onPointerDown(e) {
      if (accountBlobRef.current && !accountBlobRef.current.contains(e.target)) {
        setAccountMenuOpen(false)
        // #2392 (a11y): an outside click that lands on nothing focusable
        // leaves focus on <body>. Reclaim it for the blob trigger — deferred
        // past the browser's default mousedown focus so a click that DID
        // focus a background control (tab, button…) keeps that focus instead
        // of fighting the user's intent.
        setTimeout(() => {
          if (typeof document !== 'undefined' && document.activeElement === document.body) {
            const btn = accountBlobBtnRef.current
            if (btn) btn.focus()
          }
        }, 0)
      }
    }
    function onKeyDown(e) {
      if (e.key === 'Escape') {
        setAccountMenuOpen(false)
        const btn = accountBlobBtnRef.current
        if (btn) btn.focus()
      }
    }
    document.addEventListener('pointerdown', onPointerDown)
    document.addEventListener('keydown', onKeyDown)
    return () => {
      document.removeEventListener('pointerdown', onPointerDown)
      document.removeEventListener('keydown', onKeyDown)
    }
  }, [accountMenuOpen])
  // #1148-ux: current team name for the account blob (derived from the
  // teams list; falls back to the team row name).
  const currentOrgName =
    teams.find((t) => t.org_id === currentOrgId)?.org_name
    || team?.org_name
    || ''


  const [members, setMembers] = React.useState(null) // null = not loaded / no access
  const [inviteEmail, setInviteEmail] = React.useState('')
  const [inviteRole, setInviteRole] = React.useState('member')
  const [backupInfo, setBackupInfo] = React.useState(null)
  // #1923: terminal backups status — mirrors graphsStatus/membersStatus so a
  // failed /backups resolves to an immediate '—' card (not an eternal
  // skeleton-then-'—' after frameStale) and counts as complete for the
  // Overview loaded announce. null backupInfo alone could not distinguish
  // 'still loading' from 'failed'.
  const [backupsStatus, setBackupsStatus] = React.useState('loading')
  const [newGraphName, setNewGraphName] = React.useState('')
  // C7 #2116: per-graph key panel + one-time reveal + delete lifecycle.
  // panelKeys is null until the first load for the OPEN row (panelKeysStatus
  // distinguishes closed/loading/ok/error — mirrors graphsStatus).
  const [panelGraphId, setPanelGraphId] = React.useState(null) // open key-panel row's graph_id
  const [panelKeys, setPanelKeys] = React.useState(null)
  const [panelKeysStatus, setPanelKeysStatus] = React.useState('closed') // closed|loading|ok|error
  const [graphKeyName, setGraphKeyName] = React.useState('')
  const [graphBusy, setGraphBusy] = React.useState(false) // panel mint / graph delete in flight
  const [graphMsg, setGraphMsg] = React.useState('') // inline PANEL error (mint/revoke — renders inside the open key panel only; #2301: delete failures are page-level, never here)
  const [confirmDeleteId, setConfirmDeleteId] = React.useState(null) // custom row whose type-to-confirm delete modal is open
  const [deleteConfirmTyped, setDeleteConfirmTyped] = React.useState('') // #2701: typed word gate for the delete modal
  // #8670 (a11y): the #2577 APG containment set for the graph-delete dialog.
  // "The dialog is armed" is NOT "confirmDeleteId is set" — the modal resolves
  // its graph from the LIVE list and returns null the moment the row is gone,
  // while the id stays set. The effect is keyed on this DERIVED flag for that
  // reason: keyed on the id, a successful delete would unmount the card with the
  // background still marked inert and nothing left to release it.
  //
  // #8670 review P1: the flag models the WHOLE render gate, not just the live
  // row. The card renders only when the role still allows it (its gate is
  // `graphDeleteArmed` below, which includes the role), and `roleIsOwnerAdmin()`
  // is re-derived from `teams` on every render — a role change landing while the
  // dialog is open (`refreshTeam` after an org switch, a demotion applied from a
  // second tab) unmounts the card. A flag without the role would not change on
  // that transition, so the effect would neither re-run nor clean up and the
  // page outside the card would keep `inert` with no dialog left to release it.
  //
  // #8670 review P1 (same shape, second condition): the card is also nested in
  // the Settings home's `tab === 'graphs'` block, and `tab` can change WITHOUT a
  // click — the popstate/hashchange handler (#2509) calls `setTab` straight from
  // browser Back or an address-bar edit, and `inert` does not disable browser
  // chrome. That unmounts the card while `confirmDeleteId` and `graphs` are
  // untouched, so the flag has to carry the tab too; leaving it out strands
  // `inert` on the whole page with no dialog to release it. Returning to the
  // tab re-arms the flag, so the effect re-applies on the way back in.
  // #8670 (a11y): `graphDeleteArmed` and its background-inert containment effect
  // are declared below right after `effectiveAccessSubTab` (derived from `permData`)
  // so the delete dialog guard always matches the rendered Graphs panel, including
  // when `#/access/activity` falls back to `graphs` on OSS 404.
  const graphDeleteDialogRef = React.useRef(null)
  const graphDeleteInertRef = React.useRef(null)
  // #2392 minimal set — the restore half (see the key-create dialog above: the
  // containment moves focus into the card, so it must hand it back on close).
  const graphDeleteRestoreRef = React.useRef(null)
  const graphDeleteClose = () => {
    setConfirmDeleteId(null)
    setDeleteConfirmTyped('')
    // Release BEFORE the restore (#2577): an inert element is not focusable.
    if (graphDeleteInertRef.current) graphDeleteInertRef.current()
    restoreFocus(graphDeleteRestoreRef)
  }
  // #2701: inline graph rename (mirrors the API-Keys ✏️ inline edit).
  const [editingGraphId, setEditingGraphId] = React.useState(null) // row in inline rename (null = none)
  const [editingGraphName, setEditingGraphName] = React.useState('')
  const graphRenameCancelRef = React.useRef(false) // Escape-in-edit suppresses the blur-save
  // #2304 trash (delete = 7-day recovery window; docs/retention-and-deletion.md): rows + restore/inspect.
  const [trash, setTrash] = React.useState([])
  const [trashStatus, setTrashStatus] = React.useState('closed') // closed|loading|ok|error
  const [confirmRestoreId, setConfirmRestoreId] = React.useState(null) // trash row awaiting restore confirm
  const [trashInspectId, setTrashInspectId] = React.useState(null) // rescue panel target (or null)
  const [trashInspect, setTrashInspect] = React.useState(null) // GET /trash/{id}/points payload
  const [trashMsg, setTrashMsg] = React.useState('') // trash-section error/notice
  // Panel-request sequence — a slow open must not clobber a NEWER open's
  // panel (panelGraphId in the handler closure is stale by design).
  const graphPanelReqRef = React.useRef(0)
  const graphsLoadSeqRef = React.useRef(0)
  // ── #2728: Configured packs (Settings home 5 + the modal) ──
  // ONE state object for the whole surface: the Settings home and the
  // Graphs-tab row both open the SAME dialog, and two entry points may never
  // disagree about which graph it is editing. `packsGraphId === null` is
  // "closed"; `packsStatus` distinguishes closed/loading/ok/error so a failed
  // read is never a fabricated empty set (the remove-all state is legitimate
  // here, which makes that distinction load-bearing rather than cosmetic).
  const [packsGraphId, setPacksGraphId] = React.useState(null)
  const [packsStatus, setPacksStatus] = React.useState('closed') // closed|loading|ok|error
  const [packsBody, setPacksBody] = React.useState(null) // GET payload (revision + rows + add-list)
  const [packsDraft, setPacksDraft] = React.useState([]) // the WHOLE desired set (PUT is a full replace)
  const [packsError, setPacksError] = React.useState(null) // packErrorState(e) — one distinct state per failure
  const [packsNotice, setPacksNotice] = React.useState('') // success / out-of-band-change notice
  const [packsSaving, setPacksSaving] = React.useState(false)
  const [packsAddNs, setPacksAddNs] = React.useState('') // chosen namespace in the Add picker
  const packsReqRef = React.useRef(0) // a slow load must not clobber a NEWER graph's read
  const packsTriggerRef = React.useRef(null) // dialogFocus.js: the control that opened the dialog
  React.useEffect(() => () => cancelDeferredRestore(packsTriggerRef), [])
  // #2577 (a11y): the Configured-packs dialog is a FOURTH aria-modal surface, so
  // it owes the same two containment obligations the other three carry — Tab
  // wrapped (containTabFocus) and the background inert (applyBackgroundInert,
  // the half a keydown handler cannot do: `inert` also removes the page behind
  // the backdrop from the accessibility tree). Held in a ref because the close
  // path must release inert BEFORE restoreFocus — an element inside an inert
  // subtree is not focusable, so a synchronous restore would silently no-op.
  //
  // The third obligation is focus INTO the dialog, and it must hold in EVERY
  // state, not only once the read lands. Marking the background inert removes
  // the opener's subtree from the tab order, so the browser drops focus to
  // <body> — and the dialog's Tab/Escape handler sits on the CONTAINER, which
  // only receives keys when focus is inside it. The `ok` state autoFocuses
  // Close, but `loading` and `error` have no autofocusable control: without the
  // explicit focus below, a slow or failed read left Escape dead (and, while
  // loading, not even a control to Tab to) until it resolved. tabIndex={-1} is
  // on the container for exactly this; a control that already owns focus wins.
  const packsDialogRef = React.useRef(null)
  const packsInertRef = React.useRef(null)
  React.useEffect(() => {
    if (!packsGraphId || typeof document === 'undefined') return undefined
    const el = packsDialogRef.current
    if (!el) return undefined
    const release = applyBackgroundInert(el, document)
    packsInertRef.current = release
    if (typeof el.focus === 'function'
      && !(el.contains && el.contains(document.activeElement))) el.focus()
    return () => { packsInertRef.current = null; release() }
  }, [packsGraphId])
  React.useEffect(() => {
    if (welcomeMode && packsGraphId && !packsSaving) {
      if (packsInertRef.current) packsInertRef.current()
      setPacksGraphId(null)
    }
  }, [welcomeMode, packsGraphId, packsSaving])
  // The Settings home's own summary read (graph selector + count line). Kept
  // separate from the modal's state: the home must show a live count WITHOUT
  // the dialog being open, and the dialog always re-reads on open (a stale
  // revision would turn the first Save into a 409).
  const [packsHomeGraphId, setPacksHomeGraphId] = React.useState(null)
  const [packsHomeStatus, setPacksHomeStatus] = React.useState('idle') // idle|loading|ok|error
  const [packsHomeBody, setPacksHomeBody] = React.useState(null)
  const [packsHomeError, setPacksHomeError] = React.useState(null)
  // Its OWN sequence counter, not `packsReqRef`: that one is the DIALOG's and
  // closing the dialog bumps it. The home's read needs the same "a slow load
  // must not clobber a NEWER graph's read" guard the dialog has — switching the
  // selector A -> B while A's read is in flight otherwise paints A's count line
  // (or A's error) under B's selection, and nothing re-reads because the
  // effect's deps did not change.
  const packsHomeReqRef = React.useRef(0)
  // One-time key reveal (C7 indicator 2 / surface 4): {plaintext, title} —
  // the ONLY place a minted plaintext is ever shown. Set from a create-graph
  // or per-graph mint response; cleared on dismiss / team switch; no route
  // ever re-shows it (the API never re-serves plaintext).
  const [revealKey, setRevealKey] = React.useState(null)
  const revealKeyDialogRef = React.useRef(null)
  const [otherInertModalActive, setOtherInertModalActive] = React.useState(false)
  const [otherInertForExport, setOtherInertForExport] = React.useState(false)
  const [otherInertForReauth, setOtherInertForReauth] = React.useState(false)
  const [otherInertForGithubDisconnect, setOtherInertForGithubDisconnect] = React.useState(false)
  const [otherInertForDeleteAccount, setOtherInertForDeleteAccount] = React.useState(false)
  React.useEffect(() => {
    const sync = () => {
      setOtherInertModalActive(hasActiveInertModal(revealKeyDialogRef.current))
      setOtherInertForExport(hasActiveInertModal(exportDialogRef.current))
      setOtherInertForReauth(hasActiveInertModal(reauthDialogRef.current))
      setOtherInertForGithubDisconnect(hasActiveInertModal(githubDisconnectDialogRef.current))
      setOtherInertForDeleteAccount(hasActiveInertModal(deleteAccountDialogRef.current))
    }
    sync()
    return subscribeActiveInertModals(sync)
  }, [])
  const reauthDialogDeferred = Boolean(
    keyModalOpen || packsGraphId || createTeamOpen || otherInertForReauth,
  )
  const reauthDialogVisible = Boolean(reauthOpen && !reauthDialogDeferred)
  const exportDialogDeferred = Boolean(
    reauthDialogVisible || keyModalOpen || packsGraphId || createTeamOpen || otherInertForExport,
  )
  const exportDialogVisible = Boolean(exportDialog.open && !exportDialogDeferred)
  const revealKeyDeferred = Boolean(
    exportDialogVisible || reauthDialogVisible || keyModalOpen || packsGraphId || createTeamOpen
    || Boolean(confirmDeleteId && graphBusy)
    || otherInertModalActive,
  )
  const revealKeyVisible = Boolean(revealKey && !revealKeyDeferred && !welcomeMode && !checking && authed)
  const onIntegrationsForGithubDisconnect = tab === 'settings' && settingsSection === 'integrations'
    && !!team && !welcomeMode && !checking && authed
  const onProfileForDeleteAccount = deleteAccountGate && !welcomeMode && !checking && authed
  const githubDisconnectBlocked = Boolean(
    revealKeyVisible || exportDialogVisible || reauthDialogVisible
    || keyModalOpen || packsGraphId || createTeamOpen
    || deleteAccountArmed || otherInertForGithubDisconnect,
  )
  const deleteAccountBlocked = Boolean(
    githubDisconnectArmed || revealKeyVisible || exportDialogVisible || reauthDialogVisible
    || keyModalOpen || packsGraphId || createTeamOpen
    || otherInertForDeleteAccount,
  )
  React.useEffect(() => {
    if (onIntegrationsForGithubDisconnect) return
    if (!githubDisconnect.open) return
    if (githubDisconnectInertRef.current) githubDisconnectInertRef.current()
    githubDisconnectRestoreRef.current = null
    if (githubDisconnect.busy || githubDisconnect.result || githubDisconnect.error) {
      // Suspend `open` while off-tab so returning via Forward while another
      // modal (e.g. Configured packs) is active never mounts overlapping inert
      // dialogs, while preserving pending, completed, and failed outcomes.
      setGithubDisconnectDeferredOpen(true)
      setGithubDisconnect((s) => (s.open ? { ...s, open: false } : s))
    } else {
      setGithubDisconnectDeferredOpen(false)
      setGithubDisconnect({ open: false, busy: false, error: '', result: null })
    }
  }, [
    onIntegrationsForGithubDisconnect,
    githubDisconnect.open,
    githubDisconnect.busy,
    githubDisconnect.result,
    githubDisconnect.error,
  ])
  React.useEffect(() => {
    if (!githubDisconnectDeferredOpen || !onIntegrationsForGithubDisconnect || githubDisconnectBlocked) return
    setGithubDisconnectDeferredOpen(false)
    setGithubDisconnect((s) => (
      (s.busy || s.result || s.error) ? { ...s, open: true } : s
    ))
  }, [githubDisconnectDeferredOpen, onIntegrationsForGithubDisconnect, githubDisconnectBlocked])
  React.useEffect(() => {
    if (onProfileForDeleteAccount) return
    if (!deleteAccountOpen) return
    if (deleteAccountInertRef.current) deleteAccountInertRef.current()
    deleteAccountRestoreRef.current = null
    if (deleteAccountBusy || deleteAccountResult || deleteAccountError) {
      // Suspend `open` while off-tab so returning via Forward while another
      // modal (e.g. Configured packs) is active never mounts overlapping inert
      // dialogs, while preserving pending, completed, and failed outcomes.
      setDeleteAccountDeferredOpen(true)
      setDeleteAccountOpen(false)
    } else {
      setDeleteAccountDeferredOpen(false)
      setDeleteAccountOpen(false)
    }
  }, [
    onProfileForDeleteAccount,
    deleteAccountOpen,
    deleteAccountBusy,
    deleteAccountResult,
    deleteAccountError,
  ])
  React.useEffect(() => {
    if (!deleteAccountDeferredOpen || !onProfileForDeleteAccount || deleteAccountBlocked) return
    setDeleteAccountDeferredOpen(false)
    if (deleteAccountBusy || deleteAccountResult || deleteAccountError) {
      setDeleteAccountOpen(true)
    }
  }, [
    deleteAccountDeferredOpen,
    onProfileForDeleteAccount,
    deleteAccountBlocked,
    deleteAccountBusy,
    deleteAccountResult,
    deleteAccountError,
  ])
  const lateModalBlockingDeepLink = Boolean(
    packsGraphId || createTeamOpen || revealKey
    || (githubDisconnectDeferredOpen && onIntegrationsForGithubDisconnect)
    || (deleteAccountDeferredOpen && onProfileForDeleteAccount),
  )
  lateModalBlockingDeepLinkRef.current = lateModalBlockingDeepLink
  React.useEffect(() => {
    if (!lateModalBlockingDeepLink && !modalBlockingDeepLinkRef.current && deepLinkRef.current) {
      setDeepLinkTick((n) => n + 1)
    }
  }, [lateModalBlockingDeepLink])
  // #2392 (a11y): focus-restore holder for the reveal-key modal. The mint is
  // ASYNC (the modal mounts only when the POST resolves), so the trigger is
  // captured at the mint gesture start in createGraph/mintGraphKey — by the
  // time the response lands, busy has disabled the trigger and focus has
  // already dropped to <body>.
  const revealRestoreRef = React.useRef(null)
  // #2392 (review P1): backdrop-click dismissal must never fire on a drag
  // that STARTED inside the card. The reveal modal shows a long wrapped
  // plaintext the user may select by hand (clipboard-failure fallback); a
  // selection drag that overshoots the card boundary completes on the
  // backdrop, and a plain onClick there would destroy the one-time secret
  // mid-copy. Track the pointerdown origin — only a press that began on the
  // backdrop itself may dismiss.
  const revealBackdropPressRef = React.useRef(false)
  // #2577 (a11y): the APG dialog-modal remainder — while a modal is open its
  // tab sequence is contained (containTabFocus) and everything behind it is
  // inert (applyBackgroundInert), which is the half a keydown handler cannot
  // do: `inert` removes the background from the accessibility tree, so a
  // screen reader's virtual cursor cannot reach it either. One effect per
  // dialog, cleaned up on close; the background is restored to exactly its
  // prior state (a pre-existing inert is never stripped).
  //
  // The release is HELD in a ref because the close path must run it BEFORE
  // restoreFocus: an element inside an inert subtree is not focusable, so a
  // synchronous restore while the background is still marked silently no-ops
  // — a #2392 regression a real browser would show and jsdom cannot (it does
  // not model inert). The effect cleanup re-runs the same one-shot release
  // harmlessly.
  const createTeamDialogRef = React.useRef(null)
  const createTeamInertRef = React.useRef(null)
  React.useEffect(() => {
    if (!createTeamOpen || typeof document === 'undefined') return undefined
    if (welcomeMode || checking || !authed) return undefined
    const el = createTeamDialogRef.current
    if (!el) return undefined
    const release = applyBackgroundInert(el, document)
    createTeamInertRef.current = release
    return () => { createTeamInertRef.current = null; release() }
  }, [createTeamOpen, welcomeMode, checking, authed])
  const revealKeyInertRef = React.useRef(null)
  const revealKeyHidden = Boolean(revealKeyDeferred || welcomeMode || checking || !authed)
  React.useEffect(() => {
    if (!revealKey || typeof document === 'undefined') return undefined
    if (revealKeyHidden) return undefined
    const el = revealKeyDialogRef.current
    if (!el) return undefined
    const release = applyBackgroundInert(el, document)
    revealKeyInertRef.current = release
    if (el.focus && !el.contains?.(document.activeElement)) el.focus()
    return () => { revealKeyInertRef.current = null; release() }
  }, [revealKey, revealKeyHidden])
  // #2392 (a11y): the single create-team/reveal-key close path — every close
  // (backdrop, Escape, Cancel/Upgrade, success, Copy & done, I saved it)
  // restores focus to the opening trigger instead of dropping it on <body>.
  function closeCreateTeam() {
    setCreateTeamOpen(false)
    setCreateTeamMode('name')
    setCreateTeamPlan('')
    setCreateTeamLimitOrgId('')
    if (createTeamInertRef.current) createTeamInertRef.current()
    restoreFocus(createTeamRestoreRef)
  }
  // NOTE: the logout/team-switch revealKey clears (below) deliberately do NOT
  // route through closeRevealKey — they are context changes, not user
  // dismissals, so no focus restore is wanted there.
  function closeRevealKey() {
    setRevealKey(null)
    if (revealKeyInertRef.current) revealKeyInertRef.current()
    const restored = restoreFocus(revealRestoreRef)
    if (!restored && !deepLinkRef.current && typeof document !== 'undefined') {
      const selectors = [
        'main [role="tab"][aria-selected="true"]',
        'main h2[tabindex="-1"]',
        'main h3[tabindex="-1"]',
        'main button:not([disabled])',
        'header nav button.active',
      ]
      for (const sel of selectors) {
        const candidate = document.querySelector(sel)
        if (candidate && candidate.isConnected && !candidate.disabled && typeof candidate.focus === 'function') {
          candidate.focus()
          break
        }
      }
    }
  }
  const orgIdRef = React.useRef(null)
  const teamRefreshSeqRef = React.useRef(0) // #1906 (code-review P2): monotonic seq for the welcome-path team refreshes — a post-seed refire must win over a concurrent exit refresh (a pre-seed point_count must never clobber the post-seed count)
  // #3501: the supabase `onAuthStateChange` subscription ref was removed with
  // the subscription itself — re-validation now rides the `focus` listener
  // registered in the mount-gate effect (a 503 there does nothing; only a 401
  // bounces, #3485).
  // #2789 review P2/P1: the set of orgs that existed BEFORE the new-org
  // purchase. The poll's prefix arm is a heuristic, so it must never consider
  // one of those. It cannot live in a ref: the checkout opens in a NEW TAB
  // (`window.open`, below) and Stripe's success redirect lands THERE, so the
  // returning document has its own empty ref. The snapshot is therefore
  // written to localStorage BEFORE the popup opens and read back on return —
  // same origin, shared across tabs (sessionStorage's copy-on-open semantics
  // are not dependable). Cleared in stripReturnParams when the flow ends.
  const NEW_ORG_KNOWN_IDS_KEY = 'tt_new_org_known_ids'

  function snapshotKnownOrgIds() {
    try {
      window.localStorage.setItem(NEW_ORG_KNOWN_IDS_KEY, JSON.stringify(
        (teams || []).map((t) => t && t.org_id).filter(Boolean)))
    } catch { /* private mode — the poll falls back to its list snapshot */ }
  }

  function knownOrgIdsForPoll() {
    try {
      const raw = window.localStorage.getItem(NEW_ORG_KNOWN_IDS_KEY)
      const ids = raw ? JSON.parse(raw) : null
      if (Array.isArray(ids)) return new Set(ids)
    } catch { /* unreadable — fall through */ }
    return new Set((teams || []).map((t) => t && t.org_id).filter(Boolean))
  }

  const checkoutResetTimerRef = React.useRef(null) // Round-16: popup-flow fallback reset
  const apiKeyRef = React.useRef(null) // Round-21: live apiKey for staleness checks (state is closure-stale)
  const [checkoutPending, setCheckoutPending] = React.useState(false)
  const [billingPending, setBillingPending] = React.useState(false) // Round-25: double-click guard
  // #2789: a sticky, dismissible Billing-tab notice for the paid-new-org
  // return path — the org is provisioned by the webhook (graph work included),
  // so a slow delivery must be TOLD to the user rather than silently leaving
  // them on their old org. Deliberately separate from `capNotice` (which gates
  // the onboarding wizard and would be cleared by a team switch).
  const [billingNotice, setBillingNotice] = React.useState('')
  // P5 (code-review): distinguish 'loading' / 'ok' / 'denied' / 'error' so
  // loading and network failures never masquerade as an RBAC denial.
  const [membersStatus, setMembersStatus] = React.useState('loading')
  const [graphsLoaded, setGraphsLoaded] = React.useState(false) // Round-26: graphs card shows '—' until first load
  // #1842 P2-1: terminal graphs state — mirrors membersStatus so a failed
  // /v1/graphs resolves to a '—' card instead of an eternal shimmer (the old
  // `if (!res.ok) return` + catch{} left graphsLoaded false on any non-200).
  const [graphsStatus, setGraphsStatus] = React.useState('loading')
  // #714 (main): session detail view state
  const [selectedSessionId, setSelectedSessionId] = React.useState(null)
  const [sessionDetail, setSessionDetail] = React.useState(null)
  const [detailLoading, setDetailLoading] = React.useState(false)
  // #2002 (W6): Settings Captured-sessions view/delete state — the
  // transcript panel's fetch error (inline, per-panel) and the single-flight
  // delete (one session deleting at a time; row-level action error).
  const [sessionDetailError, setSessionDetailError] = React.useState(null)
  const [sessionDeletingId, setSessionDeletingId] = React.useState(null)
  const [sessionsActionError, setSessionsActionError] = React.useState(null)

  // #308 (R5/R7): suspension surfaces from the 403 detail (dict with
  // code === 'SUSPENDED' + appeal_url) — the banner renders it; the alert
  // list comes from the session-authed /v1/team/alerts.
  const [suspended, setSuspended] = React.useState(null)
  const [alerts, setAlerts] = React.useState([])
  const [alertsSaturated, setAlertsSaturated] = React.useState(false)
  // #10156: "we could not read the alerts" is a THIRD state, not an empty feed.
  // The panel unmounts on an empty list, so without this an outage renders as an
  // all-clear on the one screen whose job is not to hide incidents (round-23
  // review finding).
  const [alertsUnavailable, setAlertsUnavailable] = React.useState(false)
  // #14694: whether the read that backs `alerts` has SETTLED. A fourth fact beside
  // rows / cut-scan / failed-read, and the one the panel had no input for: without
  // it a `[]` feed that nothing had read yet was indistinguishable from a read that
  // came back empty, so the open panel printed "You have no notifications." over an
  // unmeasured Organization. Two real windows, both pre-existing: the chrome renders
  // BEFORE `loadAlerts` settles (`setAuthed(true)` then fire-and-forget, #1567), and
  // `switchTeam` clears the feed and then reads it asynchronously. Starts `false`
  // because nothing has been read at first paint; every settle arm below sets it,
  // including the failure arms — a FAILED read is a settled one (`unavailable`
  // carries which kind), while a read DISCARDED by the staleness guard is not, so
  // those returns deliberately leave it alone for the next Organization's own read.
  const [alertsLoaded, setAlertsLoaded] = React.useState(false)
  // #14694 (F5): whether a read for `alerts` was ever STARTED. `alertsLoaded`
  // alone cannot distinguish "a read is in flight" from "nothing ever tried",
  // and `loadAlerts` can return above its own `fetch` (no session token, no org
  // id, stale `tid`) with nothing to re-run it — so the panel needs this fact to
  // say "not checked yet" instead of claiming a check is running forever.
  const [alertsRequested, setAlertsRequested] = React.useState(false)
  // #14694 review P2: whether a read DECLINED its own preconditions, i.e. "nothing
  // will ever read this feed". `!alertsLoaded && !alertsRequested` is ALSO true for
  // the whole bootstrap window (`completeLogin` calls `loadAlerts` only after
  // several awaits), so that pair cannot tell "a read is about to start" from "no
  // read will ever start" — and warning on it flashed an amber `!` on the
  // notifications bell on every normal login. This is raised ONLY where
  // `loadAlerts` returns before its own `fetch` because the session token or
  // Organization id is absent (nothing re-runs it — `loadAlerts` is not polled and
  // not in the `[currentOrgId]` effect), and cleared the moment a read really
  // starts. A stale-Organization discard does NOT raise it: that read is abandoned
  // for a NEWER one that this selection's own flow will start.
  const [alertsUnstarted, setAlertsUnstarted] = React.useState(false)
  // #10156: the pending episode + the per-episode error. ONE row is disabled at
  // a time via `ackPending`, but that is a UI convention, NOT a single-flight
  // lock: clicking two rows starts two writes, and the first to finish clears
  // `ackPending`, re-enabling the other mid-write. Harmless (the server is
  // idempotent per episode and the list is re-read from the server afterwards) —
  // the earlier comment claimed enforcement the code does not have.
  // `ackError` is per-episode and the row shows it inline: a dismissal that
  // fails silently teaches the customer the button is broken.
  const [ackPending, setAckPending] = React.useState(null)
  const [ackError, setAckError] = React.useState(null)

  function suspendedFromDetail(detail) {
    return detail && typeof detail === 'object' && detail.code === 'SUSPENDED' ? detail : null
  }

  async function api(path, opts = {}) {
    // #3501/#4054: for the BFF session the browser holds no credential. Every
    // call goes to the SAME-ORIGIN BFF proxy (`/api/v1/...`), which resolves
    // the `__Host-session` cookie server-side and attaches the Bearer itself. A
    // client-built Authorization is stripped by the proxy anyway — building one
    // would imply a browser-held token, which the BFF session does not have.
    // `opts.useSession` is retained as a no-op for call-site stability.
    // #1835: json-body calls (onboarding-state PATCHes, etc.) must send
    // Content-Type: application/json or the server 422s on the body.
    const hasBody = typeof opts.body === 'string'
    const hdrs = { ...(opts.headers || {}) }
    // Belt-and-braces: no caller may smuggle a client-built Authorization past
    // this seam. The proxy ignores it, and a browser-held token is the exact
    // artifact #3501 removes.
    delete hdrs.Authorization
    delete hdrs.authorization
    if (hasBody && !hdrs['Content-Type'] && !hdrs['content-type']) hdrs['Content-Type'] = 'application/json'
    const res = await fetch(`${API_BASE}${path}`, { ...opts, headers: hdrs })
    if (!res.ok) {
      const body = await res.json().catch(() => ({}))
      // Round-11: attach the HTTP status — hosted_api.py returns detail strings
      // ('Invalid API key', 'Unauthorized', …), never '401', so status-based
      // checks (switchTeam re-mint) must read e.status, not message content.
      // #308: suspended teams get a dict detail — surface the appeal link.
      // #2789: a STRUCTURED detail (object with `code`) is surfaced on the
      // Error so callers branch on the machine-readable code and never on the
      // message text — the one-free-org dialog is driven by
      // `one_free_org_limit`, and `org_id` names the org its "Upgrade current
      // organization" action must target.
      const detail = body.detail
      const sus = suspendedFromDetail(detail)
      const coded = detail && typeof detail === 'object' ? detail : null
      const message = sus ? (sus.message || 'Organization suspended')
        : typeof detail === 'string' ? detail
        : (coded && typeof coded.message === 'string') ? coded.message
        : `HTTP ${res.status}`
      const err = new Error(message)
      err.status = res.status
      if (sus) err.suspended = sus
      if (coded && typeof coded.code === 'string') err.code = coded.code
      // #15900: the BFF proxy collapses an upstream 429 to a retryable 503 but
      // carries the real upstream status on the body; keep it so the demand
      // client can distinguish a definite rate-limit refusal from an uncertain
      // write without parsing prose.
      if (Number.isInteger(body.upstream_status)) err.upstreamStatus = body.upstream_status
      // #2728: `error_code` is the convention most hosted_api routes use
      // (`detail={"error_code": "PACK_SET_REVISION_CONFLICT", …}`), so a
      // surface that classifies on a machine-readable code must be able to
      // see it. Attached on its OWN field (never merged into `.code`) so no
      // existing `one_free_org_limit`/`SUSPENDED` reader changes behaviour.
      if (coded && typeof coded.error_code === 'string') err.error_code = coded.error_code
      if (coded && typeof coded.org_id === 'string') err.orgId = coded.org_id
      throw err
    }
    if (res.status === 204) return null
    return res.json()
  }

  // #3501/#4054: the same-origin BFF auth ACTION call. `/auth/*` routes live at
  // the SITE ROOT (not under the `/api` prefix `api()` targets), take the
  // HttpOnly `__Host-session` cookie, and never carry a client-built credential.
  // On failure the Error carries `status` so every caller keeps the #3485
  // distinction: a 401 from these routes means the CREDENTIALS were rejected
  // (never "your session ended"), and a 503 means a store/provider fault that
  // must be SHOWN, never turned into a redirect to /auth.
  async function authAction(path, body) {
    const res = await fetch(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      credentials: 'same-origin',
      body: JSON.stringify(body || {}),
    })
    let data = null
    try { data = await res.json() } catch { data = null }
    if (!res.ok) {
      const fallback = data && (data.message || data.detail || data.error)
      const msg = apiErrorText(res.status, data)
        || (typeof fallback === 'string' ? fallback.replace(/_/g, ' ') : '')
        || `HTTP ${res.status}`
      const err = new Error(msg)
      err.status = res.status
      throw err
    }
    return data || {}
  }

  // ── #3514: the coming-soon click's request seam ──────────────────────
  // The click is RECORDED, never delivered (epic #1714 decision #3). The policy
  // half lives in demandCapture.js; this is only the wiring onto the same-origin
  // BFF proxy every other call already uses. `recordDemand` never throws and
  // never reports a failed write as recorded, so the dialog's error state is
  // driven by the RESULT, not by an exception escaping React.
  async function recordDemandClick({ integrationKey, surface, idempotencyKey, orgId, expectedOrgKey, timeoutMs }) {
    return recordDemand({ integrationKey, surface, idempotencyKey, orgId, expectedOrgKey, request: api, timeoutMs })
  }

  // ONE scoped history read per active mount and Organization (the component
  // owns the effect). A failure returns unreadable rather than throwing.
  async function loadDemandHistory({ orgId, timeoutMs }) {
    return readDemand({ orgId, request: api, timeoutMs })
  }

  // ── #1765 identity surface: inventory fetch + link/unlink/resend handlers ──
  async function fetchIdentity() {
    if (authMode !== 'session' || !sessionTokenRef.current) return
    setIdentityLoading(true)
    try {
      const inv = await api('/v1/user/identity', { useSession: true })
      setIdentityInv(inv)
      setIdentityError('')
    } catch (e) {
      // fail-closed: no banner, error surfaced on the profile tab
      setIdentityInv(null)
      setIdentityError(e.message || 'Could not load login methods')
    } finally {
      setIdentityLoading(false)
    }
  }

  async function handleAddOAuth(provider) {
    setProfileBusy('oauth'); setProfileError('')
    try {
      const { intent_ref } = await api('/v1/user/identity/link-intent', {
        method: 'POST', useSession: true,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ provider }),
      })
      // intent-ref contract: the BFF mints the PKCE flow and makes the
      // authenticated GoTrue link-identity call server-side (`GET /auth/link`),
      // then 302s the browser. The app's ?link_flow= search param +
      // sessionStorage marker carry the ref; the mount effect POSTs
      // link-commit on return.
      //
      // #1871: persist the PRE-round-trip uid alongside the ref, exactly as the
      // same-provider re-auth does (`tt_reauth_pending`). It is the "pre" half
      // of the return-path comparison: if the provider round-trip comes back as
      // another account, the mount effect sees it and stops instead of
      // committing the link under whoever the browser is now signed in as. The
      // read is the SAME `/api/session` the mount gate uses — there is no client
      // session to ask.
      let preLinkUid = null
      try {
        const pre = await readSession()
        preLinkUid = pre.kind === 'signed-in' ? pre.user.id : null
      } catch { /* best-effort: no stored uid means no client-side comparison */ }
      try {
        sessionStorage.setItem('tt_link_flow', intent_ref)
        sessionStorage.setItem(LINK_UID_KEY, preLinkUid || '')
      } catch { /* best-effort */ }
      // Navigate — never fetch: the response is a cross-origin redirect and
      // the link call needs the server-held token, which only the BFF has.
      const linkNext = `${window.location.pathname}?link_flow=${encodeURIComponent(intent_ref)}`
      window.location.assign(`/auth/link?provider=${encodeURIComponent(provider)}&next=${encodeURIComponent(linkNext)}`)
      return
    } catch (e) {
      setProfileError(e.message || 'Could not start linking')
    } finally {
      setProfileBusy('')
    }
  }

  async function handleAddEmail(email, password) {
    setProfileError('')
    if (identityInv && identityInv.email_confirmed_at) {
      // confirmed email → password update only (#2085: creates no
      // email identity row — has_password is the tracked signal)
      setProfileBusy('email')
      try {
        // #4054: `POST /auth/update-password` (server-side; the BFF holds the
        // token and owns the F15 bulk session revocation).
        await authAction('/auth/update-password', { password })
        await fetchIdentity()
      } catch (e) { setProfileError(e.message || 'Could not add email login') }
      finally { setProfileBusy('') }
    } else {
      // unconfirmed/absent email → change-email + confirmation + set-password,
      // gated by the ReauthDialog (stolen-session ATO guardrail, plan-review
      // P1-1 — never bypass double_confirm_changes). The pending action is
      // DATA (not a closure) so it survives the provider OAuth round-trip.
      // #2479: check retry limit before opening re-auth dialog
      if (reauthAttemptRef.current >= MAX_REAUTH_ATTEMPTS) {
        setProfileError(REAUTH_EXCEEDED_MESSAGE)
        return
      }
      // #2392 (a11y): capture the opening trigger (the add-email submit
      // control) while it still owns focus — synchronous here, no await in
      // this branch.
      setProfileBusy('reauth')
      rememberFocusedTrigger(reauthRestoreRef)
      pendingReauthRef.current = { email, password }
      setReauthOpen(true)
    }
  }

  async function doChangeEmail(email, password) {
    // #4054: server-side email change (`POST /auth/set-email`). Under
    // `double_confirm_changes` a 200 means the request was ACCEPTED, not that
    // the address changed — the route reports `{changed, pending}` for that and
    // the UI must not assert more than it does.
    await authAction('/auth/set-email', { email, password })
    await fetchIdentity()
  }

  async function handleUnlink(identityId) {
    // #2392 (a11y): capture the opening trigger (the unlink/Remove button)
    // at gesture start — by the time a 403 REAUTH_REQUIRED lands below,
    // profileBusy has disabled the button and focus has dropped to <body>.
    rememberFocusedTrigger(reauthRestoreRef)
    setProfileBusy('unlink'); setProfileError('')
    try {
      await api('/v1/user/identity/unlink', {
        method: 'POST', useSession: true,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ identity_id: identityId }),
      })
      await fetchIdentity()
    } catch (e) {
      // #2479: server returns 403 REAUTH_REQUIRED when session is stale
      if (e.status === 403 && /REAUTH_REQUIRED/i.test(e.message)) {
        if (reauthAttemptRef.current >= MAX_REAUTH_ATTEMPTS) {
          setProfileError(REAUTH_EXCEEDED_MESSAGE)
          return
        }
        // #2479 code-review fix P1: if we already re-executed this pending action
        // after successful re-auth and it failed again, bail without re-opening dialog
        if (reauthRetriedRef.current) {
          setProfileError(REAUTH_EXCEEDED_MESSAGE)
          return
        }
        reauthRetriedRef.current = false
        pendingReauthRef.current = { unlinkIdentityId: identityId }
        setReauthOpen(true)
        return
      }
      setProfileError(e.message || 'Could not remove login method')
    } finally {
      setProfileBusy('')
    }
  }

  async function handleResend() {
    setProfileBusy('resend'); setProfileError('')
    try {
      await api('/v1/user/identity/resend-confirmation', { method: 'POST', useSession: true })
      await fetchIdentity()
    } catch (e) {
      setProfileError(e.message || 'Could not resend confirmation')
    } finally {
      setProfileBusy('')
    }
  }

  // #4029: confirm-CTA action for the account-delete popup. DELETE
  // /v1/user/account schedules the deletion server-side (solely-owned teams
  // are cascaded there). The response body is KEPT so the popup can confirm
  // what was removed (#4029 item 5) to a user who is still signed in; the
  // session ends on the acknowledgement (finishAccountDeletion below), never
  // before — a confirmation after logout is unreachable. Cancel is NOT this —
  // it only closes the popup (no request).
  async function deleteAccount() {
    setDeleteAccountBusy(true)
    setDeleteAccountError('')
    try {
      const body = await api('/v1/user/account', { method: 'DELETE', useSession: true })
      setDeleteAccountResult(body || {})
    } catch (e) {
      // A failed DELETE keeps the popup OPEN (armed retry) and surfaces the
      // reason in it.
      setDeleteAccountError(e.message || 'Could not delete your account — try again.')
    } finally {
      setDeleteAccountBusy(false)
    }
  }

  // #4029 item 5: the acknowledgement action on the deletion confirmation —
  // the deletion is already scheduled server-side, so this only ends the
  // session (and clears the per-session confirmation state).
  async function finishAccountDeletion() {
    setDeleteAccountOpen(false)
    setDeleteAccountResult(null)
    await logout()
  }

  async function handleReauthPassword(password) {
    setReauthBusy(true); setReauthError('')
    try {
      // #4054: server-side password grant (`POST /auth/password`). It mints a
      // NEW `__Host-session` cookie; for the BFF session the browser still
      // holds no token. A 401 here is GoTrue rejecting the CREDENTIALS — it is
      // NOT "your session ended", so it surfaces in the dialog and never
      // bounces to /auth
      // (#3485).
      await authAction('/auth/password', {
        email: (identityInv && identityInv.email) || '', password,
      })
      // #2479: success — reset attempt counter
      reauthAttemptRef.current = 0
      closeReauth()
      setReauthReason('')
      await fetchIdentity()
      const pending = pendingReauthRef.current
      pendingReauthRef.current = null
      if (pending) {
        if (pending.exportSpec) {
          reauthRetriedRef.current = true
          await runExportRequest(pending.exportSpec)
          return
        }
        if (pending.unlinkIdentityId) {
          // #2479: re-auth was for unlink — re-execute with fresh session
          reauthRetriedRef.current = true
          handleUnlink(pending.unlinkIdentityId)
          return
        }
        if (pending.promptPassword) {
          // #1765 review P1-2: in promptPassword mode the typed password IS
          // the NEW password — apply it directly (never signInWithPassword,
          // which would fail against the not-yet-set password)
          setReauthPasswordMode(false)
          await doChangeEmail(pending.email, password)
          return
        }
        await doChangeEmail(pending.email, pending.password)
      }
    } catch (e) {
      reauthAttemptRef.current += 1
      if (reauthAttemptRef.current >= MAX_REAUTH_ATTEMPTS) {
        const pendingExport = pendingReauthRef.current?.exportSpec || null
        closeReauth()
        pendingReauthRef.current = null
        setReauthReason('')
        if (pendingExport) {
          setExportDialog((prev) => ({
            ...prev,
            open: true,
            orgId: pendingExport.orgId || prev.orgId || '',
            orgName: pendingExport.orgName || prev.orgName || '',
            graphId: pendingExport.graphId || null,
            graphName: pendingExport.graphName || '',
            format: pendingExport.format || 'tortoise',
            liveOnly: Boolean(pendingExport.liveOnly),
            excludeEpisodic: Boolean(pendingExport.excludeEpisodic),
            busy: false,
            error: REAUTH_EXCEEDED_MESSAGE,
          }))
        } else {
          setProfileError(REAUTH_EXCEEDED_MESSAGE)
        }
        return
      }
      setReauthError(e.message || 'Sign-in failed')
    } finally {
      setReauthBusy(false)
    }
  }

  // #4946 item 3: the real GitHub disconnect. POSTs the endpoint that shipped
  // in #5598 (revoke at GitHub → clear locally → `github_connected: false`),
  // then refreshes the onboarding projection so the connect card reads the new
  // state. The response body is kept for the dialog: the endpoint's `revoked`
  // flag is the only thing that makes a disconnect read as clean.
  async function disconnectGithub() {
    setGithubDisconnect((s) => ({ ...s, busy: true, error: '' }))
    try {
      const res = await api(`/v1/onboarding/github/disconnect${onboardingTeamQ()}`, { method: 'POST', useSession: true })
      setGithubDisconnect((s) => ({ ...s, busy: false, result: res || {} }))
      refreshOnboarding().catch(() => {})
    } catch (e) {
      setGithubDisconnect((s) => ({ ...s, busy: false, error: (e && e.message) || 'Could not disconnect GitHub — try again.' }))
      // #4946: the endpoint clears the local credential and writes
      // `github_connected: false` UNCONDITIONALLY before it responds, so a
      // response lost in flight (a dropped connection, a proxy 504) must not
      // leave the card saying Connected. Re-read the server projection — this
      // claims nothing, it only asks — exactly as the success arm does. If the
      // request never reached the server, the read simply shows Connected.
      refreshOnboarding().catch(() => {})
    }
  }

  function openGithubDisconnect() {
    rememberFocusedTrigger(githubDisconnectRestoreRef)
    setGithubDisconnect((s) => ({ ...s, open: true, error: '', result: null }))
  }

  // Every close path (Cancel, backdrop, Escape, the outcome panel's Close): a
  // pure local close — no request, and any stale response state is dropped —
  // that also hands focus back to the opener (#2392).
  function closeGithubDisconnect() {
    // #2392: a COMPLETED disconnect clears the local credential server-side and
    // writes `github_connected: false` UNCONDITIONALLY (the endpoint always
    // clears, even when GitHub did not confirm) — so the opener is going away,
    // either already unmounted or about to be when `refreshOnboarding()` lands.
    // Never trust a successful restore in that case: the opener is still mounted
    // for the length of one refresh GET, and focusing it would drop focus onto
    // <body> the moment it unmounts. Fall back to the GitHub-connect heading
    // (tabIndex -1) instead — the same programmatic-focus-target pattern as the
    // Memory-sources heading (#3890).
    const completed = !!(githubDisconnect && githubDisconnect.result)
    // #8670: release the inert background BEFORE restoreFocus — an element
    // inside an inert subtree is not focusable, so a restore that ran first
    // would silently no-op (#2577). One-shot, so the effect cleanup is safe.
    if (githubDisconnectInertRef.current) githubDisconnectInertRef.current()
    const restored = restoreFocus(githubDisconnectRestoreRef)
    if ((!restored || completed) && typeof document !== 'undefined') {
      const heading = document.getElementById('settings-github-heading')
      if (heading && typeof heading.focus === 'function') heading.focus()
    }
    setGithubDisconnect({ open: false, busy: false, error: '', result: null })
  }

  async function handleReauthProvider(provider) {
    setReauthBusy(true); setReauthError('')
    // #1765 review P1: capture the pre-round-trip session uid — if the
    // provider sign-in switches accounts, abort the pending change-email
    try {
      // #3501/#4054: the pre-round-trip uid comes from the SAME BFF session
      // read the mount gate uses (/api/session → `{ user: { id } }`); there is
      // no client session to ask.
      const pre = await readSession()
      beforeUidRef.current = pre.kind === 'signed-in' ? pre.user.id : null
    } catch { beforeUidRef.current = null }
    try {
      // same-provider re-sign-in (a different provider with private email
      // would auto-link a NEW user → account split); resume the pending
      // action after the round-trip via the ?reauth=1 marker
      const pending = pendingReauthRef.current
      if (pending) {
        // #1765 review P1: NEVER persist the new password — store {email}
        // + the pre-round-trip uid (survives the full-page OAuth nav; the
        // return effect compares against it to detect an account switch).
        try {
          sessionStorage.setItem('tt_reauth_pending', JSON.stringify({
            email: pending.email, uid: beforeUidRef.current,
            unlinkIdentityId: pending.unlinkIdentityId,
            exportSpec: pending.exportSpec || null }))
        } catch { /* best-effort */ }
      }
      // #4054: the BFF starts the provider flow (`GET /auth/start`) and returns
      // the browser to `?reauth=1` via the persisted, re-validated `next`.
      // Navigate — the response is a cross-origin redirect.
      const reauthNext = `${window.location.pathname}?reauth=1`
      window.location.assign(`/auth/start?provider=${encodeURIComponent(provider)}&next=${encodeURIComponent(reauthNext)}`)
      if (!pending) closeReauth()
    } catch (e) {
      setReauthError(e.message || 'Sign-in failed')
      setReauthBusy(false)
    }
  }

  // #1765: identity fetch on session + window-focus refetch (kills stale
  // banner after confirm-in-another-tab / mutations)
  React.useEffect(() => {
    if (authMode !== 'session') return
    if (!sessionBooted) return  // post-boot deterministic fetch (review-fix:
                                // authMode never transitions for a session
                                // holder — the [authMode]-only effect would
                                // run pre-token and never again)
    fetchIdentity()
    lastIdentityFetchRef.current = Date.now()
    // #1765 review: throttle the focus refetch (the server does an RPC +
    // GoTrue admin GET per call — every alt-tab must not re-run both)
    const onFocus = () => {
      if (shouldRefetchOnFocus(lastIdentityFetchRef.current)) {
        lastIdentityFetchRef.current = Date.now()
        fetchIdentity()
      }
    }
    window.addEventListener('focus', onFocus)
    return () => window.removeEventListener('focus', onFocus)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [authMode, sessionBooted])

  // #1765: OAuth-return intent-ref contract — POST link-commit on return
  // (the server-authority gates must actually run), then land on Profile.
  // #1871: but ONLY when the round-trip came back as the same account, and only
  // once the account question has been answered — the verdict is `linkReturnPlan`
  // (pure, unit-tested).
  // Also resumes a re-auth-pending change-email after the provider round.
  React.useEffect(() => {
    if (!sessionBooted) return  // review-fix: the OAuth-return commit must
                                // not fire before the session loads
    const params = new URLSearchParams(window.location.search)
    const linkFlow = params.get('link_flow')
    const reauth = params.get('reauth')
    if (!linkFlow && !reauth) return
    ;(async () => {
      if (linkFlow && sessionTokenRef.current) {
        let storedUid = null
        try { storedUid = sessionStorage.getItem(LINK_UID_KEY) || null } catch { /* best-effort */ }
        // What the browser is signed in as NOW. `/api/session` is the only
        // authority (the BFF holds the session); `unavailable` is deliberately
        // not a mismatch — a transient store fault must not read as an account
        // switch (the #3485 class).
        let returnedUid = null
        try {
          const returned = await readSession()
          returnedUid = returned.kind === 'signed-in' ? returned.user.id : null
        } catch { /* best-effort */ }
        const plan = linkReturnPlan({
          mismatchFlag: params.get('link_mismatch') === '1',
          providerError: params.get('link_failed') || '',
          storedUid,
          returnedUid,
        })
        if (!plan.commit) {
          // The link did not complete as THIS account. Say so on the profile —
          // never POST link-commit from here: that is a write, and the account
          // is exactly what is in doubt (and pointless after a failed
          // round-trip).
          setProfileError(plan.notice)
          setTab('profile')
          await fetchIdentity()
          try { sessionStorage.removeItem('tt_link_flow') } catch { /* best-effort */ }
          try { sessionStorage.removeItem(LINK_UID_KEY) } catch { /* best-effort */ }
          const u = new URL(window.location.href)
          u.searchParams.delete('link_flow')
          u.searchParams.delete('link_mismatch')
          u.searchParams.delete('link_failed')
          window.history.replaceState({}, '', u.pathname + u.search + u.hash)
          return
        }
        try {
          const res = await api('/v1/user/identity/link-commit', {
            method: 'POST', useSession: true,
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ intent_ref: linkFlow }),
          })
          await fetchIdentity()
          setTab('profile')
          if (res.adoption_signal) {
            setProfileError("This email is also used by another organization — reach out if that's unexpected.")
          }
        } catch (e) {
          setProfileError(e.message || 'Could not complete linking — refresh your profile')
        } finally {
          try { sessionStorage.removeItem('tt_link_flow') } catch { /* best-effort */ }
          try { sessionStorage.removeItem(LINK_UID_KEY) } catch { /* best-effort */ }
          const u = new URL(window.location.href)
          u.searchParams.delete('link_flow')
          window.history.replaceState({}, '', u.pathname + u.search + u.hash)
        }
      } else if (reauth && sessionTokenRef.current) {
        try {
          // #1765 review P1: the provider round-trip must NOT have switched
          // accounts (a different provider auto-links a new user). The uid
          // is restored from tt_reauth_pending (a ref would reset on the
          // full-page OAuth navigation — the app remounts on return).
          let pending = pendingReauthRef.current
          pendingReauthRef.current = null
          if (!pending) {
            try {
              const raw = sessionStorage.getItem('tt_reauth_pending')
              if (raw) pending = JSON.parse(raw)
            } catch { /* best-effort */ }
          }
          await fetchIdentity()
          setTab('profile')
          // #3501/#4054: the returned identity comes from /api/session — for
          // the BFF session the browser holds no client session to read.
          const returned = await readSession()
          const returnedUid = returned.kind === 'signed-in' ? returned.user.id : null
          if (pending && pending.uid && returnedUid && returnedUid !== pending.uid) {
            setProfileError("Signed in as a different account — sign out and retry.")
            return
          }
          if (pending) {
            if (pending.exportSpec) {
              setReauthPasswordMode(false)
              setReauthReason('')
              reauthRetriedRef.current = true
              setTab('access', { accessSubTab: 'graphs' })
              setExportDialog({
                open: true,
                orgId: pending.exportSpec.orgId || '',
                orgName: pending.exportSpec.orgName || '',
                graphId: pending.exportSpec.graphId || null,
                graphName: pending.exportSpec.graphName || '',
                format: pending.exportSpec.format || 'tortoise',
                liveOnly: Boolean(pending.exportSpec.liveOnly),
                excludeEpisodic: Boolean(pending.exportSpec.excludeEpisodic),
                busy: false,
                error: '',
                notice: '',
              })
              await runExportRequest(pending.exportSpec)
              return
            }
            // #2479: check if re-auth was for unlink
            if (pending.unlinkIdentityId) {
              setReauthPasswordMode(false)
              reauthRetriedRef.current = true
              handleUnlink(pending.unlinkIdentityId)
              return
            }
            // re-prompt the NEW password (never persisted across the round-trip)
            pendingReauthRef.current = { email: pending.email, promptPassword: true }
            setProfileBusy('reauth')
            setReauthOpen(true)
            setReauthPasswordMode(true)
          }
        } catch (e) {
          setProfileError(e.message || 'Could not finish the change')
        } finally {
          try { sessionStorage.removeItem('tt_reauth_pending') } catch { /* best-effort */ }
          const u = new URL(window.location.href)
          u.searchParams.delete('reauth')
          window.history.replaceState({}, '', u.pathname + u.search + u.hash)
        }
      }
    })()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionBooted])

  // ── Billing (#310 Task 9): upgrade CTA + manage billing ──
  const ACTIVE_STATUSES = ['active', 'past_due', 'trialing']
  // #2789: the ownership-based "one free organization" entitlement — the
  // client mirror of the server's `_owned_free_org_ids` (hosted_api.py).
  // OWNERSHIP, not membership: a collaborator on someone else's free org keeps
  // their own free slot (counting memberships was the trap that motivated the
  // issue). A `pending_payment` org is not real yet and does not consume the
  // allowance. The `tier` predicate mirrors the registry (selfhost) lane — the
  // Supabase lane decides on `subscription_status` alone, so a paid-tier row
  // without an active status is counted free there and this pre-check would
  // open the NAME dialog: harmless, because the server stays authoritative and
  // its structured 402 flips the same dialog to limit mode. /v1/organizations carries
  // role + tier + subscription_status on every row, so this needs no extra
  // request — advisory UX only.
  const ownedFreeOrgs = (teams || []).filter((t) => t && t.role === 'owner'
    && (t.tier === 'free' || t.tier == null)
    && !ACTIVE_STATUSES.includes(t.subscription_status)
    && t.subscription_status !== 'pending_payment')
  // #2789 (code-review P2): the paid plans THIS deployment can actually check
  // out, in catalog order. The purchase dialog must default to the first one
  // rather than assuming `pro` is configured (a deployment may sell solo/team
  // only, and defaulting to a missing `pro` would refuse a checkout while
  // showing two usable plans).
  const newOrgPlanOptions = (t) => planOptions().filter((p) => p.tier !== 'free'
    && t?.checkout_price_ids?.[p.tier])
  const newOrgDefaultPrice = (t) => {
    const first = newOrgPlanOptions(t)[0]
    return first ? t.checkout_price_ids[first.tier] : ''
  }
  // #4815: the plan the paid-new-org purchase dialog has selected (its default
  // is set when the dialog opens). The dialog renders THIS plan's metered-tier
  // disclosure, derived from the same planOptions()/pricing.json source as the
  // Billing grid — never a second copy of the price string.
  const newOrgSelectedPlan = newOrgPlanOptions(team).find(
    (p) => team?.checkout_price_ids?.[p.tier] === createTeamPlan)
  const hasActiveSubscription = team && ACTIVE_STATUSES.includes(team.subscription_status)
  // #1623 (review P2): canceled/unpaid teams still have a Stripe customer —
  // the portal gives invoice history + cancel management.
  // #4639: the header no longer offers an Upgrade to a paid/lapsed team (and
  // no longer carries the portal button). Plan management and re-subscription
  // Upgrade live on the Billing plan grid, which still gates on this set.
  const PORTAL_STATUSES = [...ACTIVE_STATUSES, 'canceled', 'unpaid']
  const canManageSubscription = team && PORTAL_STATUSES.includes(team.subscription_status)
  // #4639: where the banner's limit nudge may send the user — checkout for a
  // free/anon team with a price, the portal for a team that already has a
  // Stripe customer, null (no nudge) otherwise. Never a dead control.
  const limitNudgeRoute = nudgeRoute(team)

  // #17106: Billing usage card plan dimensions — never computed here; the
  // server states the figures and None stays "—" (never a fabricated 0).
  const ingestState = team ? ingestUsage(team) : null
  const storageState = team ? storageUsage(team) : null
  const recallState = team ? recallUsage(team) : null
  // `nodeNext` is the next plan this deployment can actually check out (the
  // recall nudge's checkout target).
  const nodeNext = nextUpgradePlan(planOptions(), team)
  // #4386: the Graphs-tab lock line's own upgrade target. Same derivation the
  // Billing grid and the node nudge use — deliberately a SEPARATE call, so a
  // future node-specific retarget cannot silently move the graphs CTA. null
  // means the deployment sells no paid tier, and the control then renders
  // DISABLED with the honest reason rather than a button that does nothing.
  // `nextUpgradePlan` returns the PLAN; its id lives on the team's
  // server-resolved map (the same lookup the node nudge does).
  const graphUpgrade = nextUpgradePlan(planOptions(), team)
  const graphUpgradePriceId = graphUpgrade
    ? (team?.checkout_price_ids?.[graphUpgrade.tier] || '')
    : ''
  // #4773: the header control's OWN target — the tier it advertises resolved to
  // that tier's price id from the server's per-tier map. Deliberately NOT
  // `team.checkout_price_id`: that singular field is merely the server's
  // current default, so a control wired to it opens whatever price the server
  // happens to send while its label names another tier (the P2 from #4639).
  const headerUpgrade = headerUpgradeCta(team)
  // `hasUpgrade` keeps the nudge copy honest: no "upgrade for a higher
  // allowance" promise when no plan above the current one is purchasable
  // (top tier, or an empty catalog).
  const recallHint = team ? recallNudge(team, Boolean(nodeNext)) : null

  // #1623: parameterized upgrade — the Billing page, the welcome plan step,
  // the node nudge and (since #4773) the header all pass a per-tier price id
  // from team.checkout_price_ids. The only caller left on the server's
  // singular default is the error banner's generic "Upgrade plan" nudge
  // (`upgrade()` below), whose copy names no tier.
  async function upgradeToPrice(priceId) {
    // #4386: a missing price id is NOT a silent no-op. Every render site
    // disables/skips the control when no checkout is possible, so this branch
    // is a backstop — but it is the choke point the silence originated from,
    // and it fails LOUD so "the button did nothing" cannot come back through
    // a future call site that forgets the gate.
    if (!priceId) {
      setError(CHECKOUT_UNAVAILABLE_REASON)
      return
    }
    if (checkoutPending) return
    setCheckoutPending(true)
    try {
      const { checkout_url } = await api('/v1/billing/checkout', {
        useSession: true,  // #1148: management → session JWT when signed in
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ price_id: priceId }),
      })
      const win = window.open(checkout_url, '_blank')
      // Round-13: async-fetch-then-open is popup-blocked in Firefox/Safari —
      // don't leave the Upgrade button stuck at 'Opening checkout…'.
      if (!win) {
        setCheckoutPending(false)
        setError('Popup blocked — allow popups for app.premiselabs.co and try again.')
      } else {
        // Round-16 (P2): Stripe's success redirect (?session_id) lands in the
        // POPUP tab, never this one — the URL-param poll never fires here.
        // Bounded fallback so the button self-heals without a reload; the
        // cancelled/session_id paths clear this timer.
        window.clearTimeout(checkoutResetTimerRef.current)
        checkoutResetTimerRef.current = window.setTimeout(() => setCheckoutPending(false), 90000)
      }
    } catch (err) {
      setError(err)
      setCheckoutPending(false)
    }
  }

  async function upgrade() {
    await upgradeToPrice(team?.checkout_price_id)
  }

  async function manageBilling() {
    if (billingPending) return // Round-25: double-click guard — no duplicate portal tabs
    setBillingPending(true)
    try {
      const { portal_url } = await api('/v1/billing/portal', { method: 'POST', useSession: true })
      // Round-14: mirror upgrade() — async-fetch-then-open is popup-blocked in
      // Firefox/Safari; surface it instead of silently no-opping.
      if (!window.open(portal_url, '_blank')) {
        setError('Popup blocked — allow popups for app.premiselabs.co and try again.')
      }
    } catch (err) {
      setError(err)
    } finally {
      setBillingPending(false)
    }
  }

  // Success-return path: ?session_id=... triggers a refetch loop until the
  // webhook flips subscription_status to active; ?checkout=cancelled clears
  // the pending flag. Both params are stripped from the URL after handling.
  // #2789: the paid-new-org flow returns to
  // ?session_id=...&new_org=<id>&new_org_name=<name> — the org does not exist
  // until the webhook provisions it, so the loop waits for it to appear in
  // /v1/organizations and then switches to it (instead of polling the CURRENT org's
  // subscription_status, which is a different org). It matches the id OR the
  // intended name because the pre-minted id is not always the real id: on the
  // registry (selfhost) lane `team_create` mints its own.
  React.useEffect(() => {
    const params = new URLSearchParams(window.location.search)
    const sessionId = params.get('session_id')
    const newOrgId = params.get('new_org')
    const newOrgName = params.get('new_org_name')
    const cancelled = params.get('checkout') === 'cancelled'
    const stripReturnParams = () => {
      params.delete('session_id')
      params.delete('new_org')
      params.delete('new_org_name')
      params.delete('checkout')
      // the new-org flow is over — drop the pre-purchase snapshot with it
      try { window.localStorage.removeItem(NEW_ORG_KNOWN_IDS_KEY) } catch { /* ignore */ }
      window.history.replaceState({}, '', `${window.location.pathname}${params.toString() ? `?${params}` : ''}${window.location.hash}`)
    }
    if (sessionId || newOrgId) {
      let tries = 0
      let switches = 0
      // Round-13 (P2): a mid-poll team switch must not let a tick land the
      // OLD team's data under the NEW team's switcher — capture the team at
      // poll start and bail when it changes.
      const teamAtPollStart = orgIdRef.current
      // #2789 review P2: the orgs that already existed when this purchase
      // STARTED (a tree-shared snapshot — see NEW_ORG_KNOWN_IDS_KEY). The
      // prefix arm below is a heuristic, so it must never match one of THESE
      // — that is what stops buying "Beta" while owning "Beta Corp" from
      // switching to the wrong org.
      const knownOrgIds = knownOrgIdsForPoll()
      const poll = setInterval(async () => {
        tries += 1
        try {
          if (newOrgId) {
            const list = await loadTeams()
            // #2789 review P2: a long name is TRUNCATED server-side when it is
            // disambiguated (`_new_org_collision_name` → `name[:55] + " " +
            // id[:8]`), so the prefix arm must truncate the intended name the
            // same way — otherwise a 56–64 char name never matches and a paid
            // user is wrongly told provisioning is slow.
            // #16812: code-point-safe prefix (mirrors `_new_org_collision_name`).
            const newOrgNamePrefix = orgNameCollisionPrefix(newOrgName)
            const match = (list || []).find((t) => t && (t.org_id === newOrgId
              || (newOrgName && !knownOrgIds.has(t.org_id) && t.org_name === newOrgName)
              // #2789 review P2: the prefix arm is a HEURISTIC, so it must only
              // consider orgs that did not exist when the poll started —
              // otherwise buying "Beta" while owning "Beta Corp" (or re-buying
              // "Acme" when "Acme <id>" already exists from a prior collision)
              // would switch the user to that OLD org and suppress the notice.
              || (newOrgNamePrefix && !knownOrgIds.has(t.org_id)
                && String(t.org_name || '').startsWith(newOrgNamePrefix))))
            if (match) {
              switches += 1
              if (switches === 1) switchTeam(match.org_id)
              tries = 5
            }
          } else {
            const t = await refreshTeam(undefined, teamAtPollStart)
            if (t && ACTIVE_STATUSES.includes(t.subscription_status)) { tries = 5 }
          }
        } catch { /* webhook may not have landed yet */ }
        if (tries >= 5) {
          clearInterval(poll)
          setCheckoutPending(false) // Round-15: popup flow never returns the param to this tab — don't stay stuck
          if (newOrgId && !switches) {
            // #2789 (code-review P2): the org is provisioned by the webhook,
            // which also does graph work — a slow delivery is normal. Tell the
            // user instead of silently leaving them on the old org with no
            // message. The notice lives on the Billing tab, so land there too
            // (the success return otherwise opens on the overview tab, where
            // the notice would never be seen); the params are stripped, so the
            // notice must be sticky.
            setBillingNotice("Your new organization is being set up — it will appear in the organization switcher shortly (refresh in a few moments if you don't see it).")
            setTab('billing')
          }
          stripReturnParams()
        }
      }, 2000)
      return () => clearInterval(poll)
    }
    if (cancelled) {
      window.clearTimeout(checkoutResetTimerRef.current)
      setCheckoutPending(false)
      stripReturnParams()
    }
  }, [team?.subscription_status])

  // ── Session auth: on load, try the shared cookie session ──
  // #1643 (review P2-1): read the onboarding state on mount so completed
  // users never see the re-entry card again (the completion marker is
  // persisted server-side). #1728 Slice 3: the same read now feeds the full
  // Memory-sources surface (three toggles).
  async function refreshOnboarding() {
    // #1893 (code-review P1): response-identity guard — capture the team at
    // CALL time and bail if the team moved before the response lands (a
    // switchTeam during the in-flight GET must not land team A's onboarding
    // under team B, and must not clear the switch-stale flag for a stale
    // team). Mirrors the Round-10 _teamAtCall pattern in loadAll/loadGraphs.
    const _teamAtCall = orgIdRef.current
    // #3428/#2937 (lane B3, review cycle 5 item 3): this call's monotonic
    // sequence number — captured before the await so a response can be told
    // apart from one issued LATER (see the apply guard below).
    const _seq = ++onboardingRefreshSeqRef.current
    // #3428/#2937 (lane B3, review cycle 8 item 1): `_superseded` is
    // FUNCTION-scoped, declared before the try. Declared inside the try (cycle 7
    // item 3) it was in the TDZ at the early no-session exit and completely
    // UNBOUND in the `catch` (a try-scoped `const` is not in scope there), so
    // EVERY error path threw `ReferenceError` instead of returning the
    // discriminated outcome. It is assigned after each await, immediately before
    // each use, so it always reflects the latest issued sequence.
    let _superseded = false
    try {
      if (!sessionTokenRef.current) {
        // Mount race (#1838): the onboarding-state GET rides the session —
        // the mount gate sets `sessionTokenRef.current` once its `/api/session`
        // read resolves, but this mount effect fires first. Wait for the session
        // to materialize (bounded) instead of firing an unauthenticated GET that
        // 401s ("Missing session token"). A null result means the session is
        // genuinely absent (or the auth lib failed to load — the gate bounces
        // to /auth / renders the auth-unavailable card), so returning is
        // correct: the loading surface just stays in its idle state.
        // #3501/#4054: for the BFF session the browser holds no client-side
        // session to wait for. Ask the BFF instead (`/api/session`, same-origin
        // — the HttpOnly `__Host-session` cookie authorizes it). A positive
        // identity is the session being present; a 503 (store fault) and a 401
        // (signed out) BOTH land in the else — this read only decides whether
        // to issue the GET below. It is NOT a sign-out path: the mount gate
        // owns that decision and keeps 401 and 503 distinct (#3485).
        const live = await api('/session').catch(() => null)
        _superseded = _seq < onboardingRefreshSeqRef.current
        if (live && live.user && live.user.id) {
          // Presence sentinel, same value as the module-scope SESSION_PRESENT
          // (named constants are out of reach of the extracted-function test
          // harness in refreshOnboardingExec.test.js, which compiles this body
          // with `new Function(...deps)`).
          sessionTokenRef.current = 'session'
        } else {
          // #3428/#2937 (lane B3, review cycle 7 item 3): this exit and the two
          // below return the SAME discriminated outcome as the success path —
          // the poll consumes the shape, and a bare `false` also cleared the
          // loading flag for a response a newer refresh already superseded.
          if (!_superseded) setOnboardingLoading(false)
          return { applied: false, superseded: _superseded }
        }
      }
      // #1893 (code-review P1): pin the SELECTED team so multi-membership
      // users read/write the team the scope surface shows (the server
      // defaults to memberships[0] without it). orgIdRef mirrors
      // currentOrgId but is set synchronously in switchTeam (no render
      // closure race).
      const st = await api(`/v1/onboarding/state${onboardingTeamQ()}`, { useSession: true })
      // #1893 (code-review P1): apply ONLY a team-pinned response. The mount
      // `[]`-effect GET fires before the mount gate sets orgIdRef (captured
      // _teamAtCall = null) — applying it would seed memberships[0]'s scope
      // under the selected team (wrong for multi-membership users) and let
      // hydration latch the wrong team's data before the currentOrgId
      // effect's pinned refetch lands. The pinned refetch is authoritative;
      // the unpinned mount GET is discarded (harmless — the refetch corrects
      // onboarding, and the first-timer 403-swallow path is unaffected).
      // review cycle 4 (item 11): `applied` — a refresh is 'landed' only when
      // its projection was actually APPLIED below. The unconditional `return
      // true` reported success for a DISCARDED response (the team-identity guard
      // skipped `setOnboarding`, and a body without `st.onboarding` fell through
      // both), so the poll reset its failure counter and cleared the stall
      // notice while the projection never moved.
      let applied = false
      // #3428/#2937 (lane B3, review cycle 5 item 3): a SUPERSEDED response is
      // never applied. If a newer request was issued while this one was in
      // flight, this one is stale by definition and is dropped; `_superseded`
      // is returned as a success below so the poll does not count it as a
      // failed check.
      _superseded = _seq < onboardingRefreshSeqRef.current
      if (st && st.onboarding && _teamAtCall && orgIdRef.current === _teamAtCall && !_superseded) {
        // code-review P1: this response is for the CURRENT team (the team
        // did not move while the GET was in flight) — clear the switch-stale
        // flag so hydration can proceed.
        onboardingStaleRef.current = false
        onboardingLatestRef.current = st.onboarding
        setOnboarding(st.onboarding)
        setOnboardingOrgId(_teamAtCall)
        // ⛔ STRICTLY `=== true`. The graph-down arm serves
        // `onboarding_complete: "unavailable"` (`hosted_api.py` — "graph-down must
        // NEVER fabricate a completion verdict"), and this is the flag's ONLY writer,
        // so a truthiness read latches `true` for the session: a not-yet-onboarded
        // user loses the re-entry door (`showReentryCard` requires
        // `!onboardingComplete`) and never gets it back without a reload, after an
        // outage that may have lasted one request. The strict form is this codebase's
        // convention for the sentinel — `setupGuide.js` (`onboarding_complete ===
        // true`), `wizardFlow.js` (`!== true`, with a comment naming the string), and
        // the server's own consumer (`mcp_server.py`: `bool(complete) if
        // isinstance(complete, bool) else False`). ⛔ NOT `overview.js`: it stopped
        // reading this field (its own comment records that), so a reader following a
        // citation there finds the opposite claim.
        if (st.onboarding.onboarding_complete === true) setOnboardingComplete(true)
        applied = true
      }
      // review cycle 6 (item 3): the loading flag belongs to THIS request. A
      // superseded response must not flip it while the newer request is still in
      // flight — it was the one mutation the monotonic apply guard did not cover.
      if (!_superseded) setOnboardingLoading(false)
      // #3428/#2937 (lane B3, review cycle 3 P2-8): the step-3 poll has to be
      // able to tell a landed refresh from a failed one, and this function
      // swallows its own errors (the swallow is deliberate — see the catch
      // below), so it RETURNS the outcome instead. Callers that only fire and
      // forget keep working unchanged; the poll counts the `false`s.
      // review cycle 5 (item 3): a SUPERSEDED response is not a failure of THIS
      // check, and a newer refresh owns the truth.
      // review cycle 6 (item 4): it is not a SUCCESS either. The outcome is
      // DISCRIMINATED — `{ applied, superseded }` — so the poll banks a success
      // only on `applied` and treats `superseded` as neutral. The old
      // `applied || _superseded` reported a DISCARDED response as landed
      // (cycle 4 item 11's defect in a new form): it reset the failure counter,
      // cleared the stall notice and advanced the success backoff for a
      // projection that never moved.
      return { applied, superseded: _superseded }
    } catch (e) {
      // #1847/#2323 (Option B): first-timer org-create race — the mount-time
      // refreshOnboarding() fires BEFORE the org exists (a teamless first-
      // timer is no longer provisioned at mount; the org-create step submit
      // provisions via tenant-provision), so the GET 403s 'No team
      // membership' and the MemorySources panel would render its error card
      // until reload. Swallow ONLY that exact no-team 403, discriminated by
      // ref (Round-11: status-based checks read e.status / refs, not message
      // content): orgIdRef is provably null at swallow time for the
      // first-timer pre-org-create case (provisionInApp never sets it; the
      // currentOrgId effect only fires post-provision), and being a ref it
      // has no stale-closure trap (the mount effect closes over the
      // first-render [], so teamsList.length would wrongly swallow cross-team
      // 403s for returning users). Suspended teams return a dict detail →
      // e.suspended is set, and a successful /v1/organizations with a still-403
      // onboarding leaves orgIdRef set — both fall through to the normal
      // error state (honest, retryable card) below: keeping the loading
      // state leaves the panel in its initial state;
      // finishWelcomeLoads() re-fires this after org-create + provisioning
      // and is the authoritative load.
      // review cycle 8 item 1: re-read the sequence AFTER the rejection (the
      // awaited call never resolved, so no post-await assignment ran) — reading
      // an unbound identifier here was the ReferenceError the P0 fixes.
      _superseded = _seq < onboardingRefreshSeqRef.current
      if (e && e.status === 403 && !e.suspended && !orgIdRef.current) return { applied: false, superseded: _superseded }
      // #3428/#2937 (lane B3, review cycle 7 item 3): a superseded REJECTION is
      // superseded-aware too — the newer in-flight refresh owns the loading
      // flag (cycle 6's side-effect-free claim covered only the response path).
      if (!_superseded) setOnboardingLoading(false)  // best-effort — the surface renders its error state
      return { applied: false, superseded: _superseded }
    }
  }
  React.useEffect(() => { refreshOnboarding() }, [])  // eslint-disable-line react-hooks/exhaustive-deps

  // ── #1643 wizard actions ────────────────────────────────────────────────
  // #1997 (W1): LEGACY #1643 step labels — ARCHIVED-not-deleted (A0 rollback
  // path, epic §8; the DE2E-1 archived-not-deleted assertion greps this +
  // the LEGACY_WIZARD_ARCHIVED marker below). The LIVE wizard renders
  // WIZARD_STEPS (wizardFlow.js) — 5 human steps.
  const wizardSteps = ['Connect your tool', 'Memory sources', 'Your agent\'s toolkit', 'Seed your graph', 'You\'re set']
  // #1997 (W1): ARCHIVED flag — the legacy #1643 wizard render JSX below
  // is the A0 gate's rollback surface (partial revert restores it); it is
  // NEVER rendered by the live wizard. #4335 intentionally edited its welcome
  // plan-chooser fallback (marketing "See pricing" link → honest disabled CTA)
  // so a rollback cannot resurrect the marketing link — the block is therefore
  // no longer byte-identical end-to-end (see the overview.test.js line-count
  // canary, kept in sync). Flipping this back to true + re-enabling the
  // welcomeOriented gate restores the legacy surface (rollback drill, epic §8).
  const LEGACY_WIZARD_ARCHIVED = false
  // #1997 (W1): org-create + fork-card state for the 5-step wizard.
  const [wizardOrgName, setWizardOrgName] = React.useState('')
  const [wizardWebsite, setWizardWebsite] = React.useState('')
  const [websiteError, setWebsiteError] = React.useState('')
  const websiteStatus = useOnboardingWebsite(welcomeMode && !isBuildFork ? currentOrgId : '')
  const [wizardOrgError, setWizardOrgError] = React.useState('')
  const [wizardOrgBusy, setWizardOrgBusy] = React.useState(false)
  const [wizardForkBusy, setWizardForkBusy] = React.useState(false)
  const [wizardForkPending, setWizardForkPending] = React.useState('')
  const [wizardForkError, setWizardForkError] = React.useState('')
  // `wizardForkChosen` is declared ABOVE the step-announcement effect (review
  // cycle 5 item 4) so `isBuildFork` can be a DEP of it without a TDZ.
  // #1998 (W2) / #3428 (lane B3): connect-step busy state. The advance no
  // longer WRITES the harness-connected checkpoint — that click-writer was
  // deleted, so this flag covers the refresh that sharpens the done step's read
  // of the server projection.
  const [wizardConnectBusy, setWizardConnectBusy] = React.useState(false)
  // #14907 wave 3 (DECISION 13): `{ names: [...] }` while the advance warning is
  // open, `null` otherwise. The NAMES are captured when it opens, so the dialog's
  // heading is stable while the user reads it even if the projection moves under
  // them (a live-updating dialog heading is a thrash nobody asked for).
  const [wizardAdvanceWarn, setWizardAdvanceWarn] = React.useState(null)
  // The projection request can outlive the choices it was checking. Drop
  // the old answer even if the person exits and reopens the same setup.
  const wizardCheckEpoch = React.useRef(0)
  React.useLayoutEffect(() => {
    wizardCheckEpoch.current += 1
    setWizardConnectBusy(false)
    setWizardAdvanceWarn(null)
  }, [welcomeMode, authed, currentOrgId, wizardStep, isBuildFork, capNotice,
    wizardHarnessesKey, wizardLocalLanes])
  const wizardAdvanceWarnRef = React.useRef(null)
  // #2392 a11y: the trigger the dialog must return focus to. Declared beside the
  // refs above for the same TDZ reason the effect is.
  const wizardAdvanceRestoreRef = React.useRef(null)
  // ⛔ Do NOT add a `tabIndex`/focus target to the <h1> for this dialog: "Continue
  // anyway" is covered by the step-announcement effect (it focuses `wizardCardRef`),
  // and a browser assertion written for a heading fallback passed on BOTH the pre-fix
  // and post-fix builds — a pin that cannot red. The fallback that DOES earn its place
  // is the wizard region, for the closes that stay on the step where the capture can
  // be empty (see the cleanup below).
  // #14907 wave 3: the advance warning is a real modal — the background goes
  // inert, focus moves into it, and on close it goes BACK to the trigger
  // (#2392's set: `applyBackgroundInert` + `containTabFocus` + Escape + restore).
  // ⛔ The restore lives in the CLEANUP, not in each close handler: three paths
  // dismiss the dialog (Escape, backdrop, and the two buttons) and a restore
  // written beside one of them silently misses the others — the shape this file
  // has already paid for once. The cleanup runs on every close because the effect
  // is keyed on a DERIVED boolean, so it fires even though the dialog's own node
  // is gone by then.
  // ⛔ "Continue anyway" NEEDS NO SPECIAL CASE HERE: it advances a step, and the
  // step-announcement effect (`wizardCardRef.current.focus()`) moves focus into the
  // wizard region on every step change. The GUARANTEE is React's, not a declaration
  // order: all passive-effect DESTROYS run before all SETUPS, so that effect wins
  // wherever it is declared. Measured on a build of the pre-fix commit, focus was
  // already off `<body>` on that path — which is why a HEADING fallback written here
  // was dead code and was removed.
  // ⛔ But the restore can also return null on a STAY-PUT close (Escape, backdrop,
  // "Let me try again"): `rememberFocusedTrigger` refuses `<body>`, so a browser that
  // does not focus a button on mouse click (WebKit/Gecko on macOS) captures nothing
  // and there is no trigger to return to. Without a landing those closes drop focus
  // on `<body>` — the very defect this restore exists to fix. So the fallback is the
  // WIZARD REGION, the same destination the step effect uses: correct for both paths
  // and idempotent when the step effect also runs.
  // ⛔ AND THE EFFECT LIVES HERE, beside the state, and NOT up with the poll effects
  // (where it was first written): `wizardAdvanceWarn` is a `const` declared at
  // this line, so a derivation up there reads it in its TDZ and the whole
  // dashboard renders BLANK — the #2426/#3728 white-screen class, caught here by
  // the Playwright journey (every test in the module failed on an empty <body>)
  // rather than by any unit test.
  const wizardAdvanceWarnArmed = Boolean(wizardAdvanceWarn)
  React.useEffect(() => {
    if (!wizardAdvanceWarnArmed || typeof document === 'undefined') return undefined
    const el = wizardAdvanceWarnRef.current
    if (!el) return undefined
    const release = applyBackgroundInert(el, document)
    if (typeof el.focus === 'function'
      && !(el.contains && el.contains(document.activeElement))) el.focus()
    // Release BEFORE restoring: focusing a node inside an inert subtree is a
    // no-op, which is how the three inline dialogs used to drop focus on <body>.
    return () => {
      release()
      if (!restoreFocus(wizardAdvanceRestoreRef) && wizardCardRef.current) {
        wizardCardRef.current.focus()
      }
    }
  }, [wizardAdvanceWarnArmed])
  const [wizardKeyMode, setWizardKeyMode] = React.useState('included')
  // #1998 fold-in (durable connect key, PR #2161 finding): the connect step's
  // universal command must embed a DURABLE key. #2246 (ADR-010): the browser
  // never holds an API key — the gate sources from the usable
  // durable ROWS or the first-timer welcomeKey, and when a usable durable
  // exists the wizard mints a fresh provisioned key on demand (POST
  // /v1/team/keys) — held HERE in-memory, shown once in the command snippet;
  // cap error routes to REVOKE in the API Keys tab — a revoked row leaves the
  // gate's count, freeing a slot. Rotate cannot work at the cap: its
  // replacement mint rides that same capped route before the old row is
  // revoked.
  const [wizardDurableKey, setWizardDurableKey] = React.useState('')

  // #2361 review-r1 (I6): the connect-step key is shown ONCE — an accidental
  // close right after copy loses it. Warn while a fresh plaintext is live.
  React.useEffect(() => {
    if (!(welcomeMode && (welcomeKey || wizardDurableKey))) return undefined
    const warn = (e) => { e.preventDefault(); e.returnValue = '' }
    window.addEventListener('beforeunload', warn)
    return () => window.removeEventListener('beforeunload', warn)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [welcomeMode, welcomeKey, wizardDurableKey])

  const [wizardDurableBusy, setWizardDurableBusy] = React.useState(false)
  const [wizardDurableError, setWizardDurableError] = React.useState('')
  // #3428/#2937 (lane B3, review cycle 3 P2-7): the wizard's OWN mint 402. It
  // is a different signal from `capNotice` (set only by the Keys-tab
  // create/rotate 402s), so an owner who hits the cap inside the wizard needs
  // this flag to stop the done step promising "running it creates a fresh key".
  const [wizardDurableCapped, setWizardDurableCapped] = React.useState(false)
  // #1998 fold-in: optional paste-your-own-durable-key fallback (closes the
  // 402-cap loop — a user at max_api_keys revokes a key in the API Keys tab to
  // free a slot, then creates one here or pastes a key they already hold;
  // rotate cannot work at the cap — its replacement mint rides the same capped
  // route before the old row is revoked).
  const [wizardDurablePaste, setWizardDurablePaste] = React.useState('')
  // #2325: paste-your-own is an ESCAPE behind a disclosure for owner/admin
  // (their primary is the mint CTA below) — never a parallel third
  // affordance sitting next to the primary action. Members (no in-dashboard
  // mint) always see the paste box: it is their only path.
  const [wizardShowPaste, setWizardShowPaste] = React.useState(false)
  // #1997 (W1) / #3913: the dashboard writes NO `catalog-presented` mark. The
  // render-time effect that marked it when the catalog rendered was removed,
  // and the build-fork PICK handler's optional mark is gone too (owner ruling
  // 2026-09-20: the build fork completes on the two acts the server OBSERVES —
  // harness-connected + first-points-filed — so nothing the browser does is a
  // completion input). The step id stays ACCEPTED server-side (existing orgs
  // carry it), which is why no client writer is needed.

  // #2004 (W8): the registry-backed builder catalog — fetched ONCE per
  // session from GET /v1/capabilities (tortoise/tool_registry.py
  // CAPABILITY_CATALOG) when the build fork renders. #2763: that is the FORK
  // CARD (wizardStep 1) — the SAME step that renders the catalog — not the
  // connect step one later, where the payload had no reader (the gate named
  // step 2, so the fetch could never reach the only call site). The static
  // placeholder in wizardFlow.js renders until the fetch resolves and stays
  // as the OFFLINE fallback (same names — never a blank catalog; the
  // registry-presented swap is SOURCE-only; the dashboard fires NO
  // catalog-presented step edge at all — #3913, it is an accepted server id,
  // never a client write).
  const [wizardCatalog, setWizardCatalog] = React.useState(null)
  const catalogFetchedRef = React.useRef(false)
  React.useEffect(() => {
    if (wizardStep !== 1) return
    const buildFork = (onboarding && onboarding.fork === 'build') || wizardForkChosen === 'build'
    if (!buildFork || catalogFetchedRef.current) return
    catalogFetchedRef.current = true
    api('/v1/capabilities', { useSession: true })
      .then((res) => { if (res && Array.isArray(res.modules) && res.modules.length > 0) setWizardCatalog(res.modules) })
      .catch(() => { catalogFetchedRef.current = false })  // transient failure → retry on next effect run; meanwhile the offline fallback renders (honest degrade)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [wizardStep, wizardForkChosen, onboarding && onboarding.fork])

  // #2936: the ONE copy-attribution beacon. The live connect step's cards
  // (via WizardPromptCard's `onCopied`) and the ARCHIVED #1643 render's
  // `wizardCopy` both go through here, so the server-vocabulary mapping in
  // harnesses.js is applied on every path and the request shape has one home
  // (the PATCH call-site count in tests/test_dashboard_client_paths_resolve.py
  // stays 6 because sites MOVE here rather than being added).
  //
  // The leaf is resolved FIRST and an unresolvable one sends NOTHING. Handing
  // the server a value outside its frozen vocabulary is not harmless: the
  // handler reports it to the unregistered-value sink (#3821) — a beacon that
  // never fired and a beacon the server dropped must not look the same.
  //
  // `section` follows #235/#529's vocabulary by ARTIFACT, which is why the
  // connect step's cards are 'both' and not 'prompt': 'config' is the setup
  // command / config block, 'prompt' is a prompt the user hands their agent,
  // and 'both' is ONE copy carrying the config instructions AND the prompt.
  // The connect-step bodies interpolate the MCP URL, the key and the skills
  // install in the same block as the instruction to the agent, so they are the
  // live wizard's replacement for the legacy setup-command copy ('config').
  // The section population is pinned against the server enum by
  // tests/test_onboarding_endpoints.py::test_cross_surface_harness_vocab_contract.
  function wizardBeacon(harness, section) {
    const attributed = analyticsHarnessOf(harness)
    if (attributed == null) return
    api(`/v1/onboarding/state${onboardingTeamQ()}`, { method: 'PATCH', useSession: true,
      body: JSON.stringify({ harness: attributed, section }) }).catch(() => {})
  }

  async function wizardCopy(text, label) {
    // #2935: see wizardCopyStep — same decorative try, same false 'Copied ✓'.
    if (!(await copyText(text))) {
      // #2935 (review P2): see wizardCopyStep — the connect step's primary
      // control must not refuse in silence.
      setWizardCopied(COPY_FAILED)
      // #2935 (review P1): conditional, NOT an unconditional ''. The 'harness'
      // success path is deliberately STICKY (it arms no timer, #1691), so a
      // stale failure timer firing 4s later wiped that success — and with it the
      // Continue affordance, which is gated on wizardCopied === 'harness'.
      setTimeout(() => { if (mountedRef.current) setWizardCopied((c) => (c === COPY_FAILED ? '' : c)) }, 4000)
      return
    }
    setWizardCopied(label)
    if (label !== 'harness') {
      // #1691: the harness label is STICKY on purpose — the positive
      // 'I've set it up — Continue' affordance must persist after the user
      // copies and goes to paste/run it (the 1.6s flash timer would eat
      // it). It resets on harness-tab switch and on step change instead.
      setTimeout(() => { if (mountedRef.current) setWizardCopied((c) => (c === label ? '' : c)) }, 1600)  // review: mounted-guard the flash timer
    }
    // #2936: the shared emitter, so this ARCHIVED render cannot drift from the
    // live connect step's cards. The legacy setup-command copy is the CONFIG
    // artifact (`section: 'config'`).
    wizardBeacon(wizardHarness, 'config')
  }

  const stopGithubPoll = () => {
    if (wizardGithubPollRef.current) { clearInterval(wizardGithubPollRef.current); wizardGithubPollRef.current = null }
  }

  // ── #1728 Slice 3 (Task 16): bounded poll pattern ──
  // tries + terminal-status short-circuit; the handle lives in a ref
  // (cleared on success + unmount); per-team staleness guard. Deliberately
  // does NOT copy the old github connect poll's dangling-timer anti-pattern.
  //
  // #1926: the poll releases only its OWN interval handle (`releaseOwn`), so a
  // tick already in flight when the source is toggled off — or one superseded
  // by a NEW poll for the same ref — can never clear the handle that replaced
  // it. A stale tick also applies NO onStatus/onDone, so a completion that
  // lands after the toggle-off never surfaces (the caller owns the identity
  // via `isStale`; a caller that omits it keeps the pre-#1926 behavior).
  function startBoundedPoll(ref, { url, interval = 3000, maxTries = 40, isTerminal, onStatus, onDone, isStale }) {
    stopBoundedPoll(ref)
    const teamAtStart = orgIdRef.current
    const stale = () => typeof isStale === 'function' && isStale()
    let handle = null
    const releaseOwn = () => {
      const mine = handle
      handle = null
      if (mine != null) clearInterval(mine)
      // only clear the shared ref when it still points at OUR handle
      if (ref.current === mine) ref.current = null
    }
    let tries = 0
    const tick = async () => {
      tries += 1
      if (orgIdRef.current !== teamAtStart) { releaseOwn(); return }  // per-team staleness guard
      if (stale()) { releaseOwn(); return }
      try {
        const job = await api(url, { useSession: true })
        if (stale()) { releaseOwn(); return }
        if (onStatus) onStatus(job)
        if (job && isTerminal(job)) { releaseOwn(); if (onDone) onDone(job); return }
      } catch (e) {
        if (stale()) { releaseOwn(); return }
        // 404 = the in-memory job was evicted (1h TTL) — a TERMINAL state
        // the UI renders honestly ("status expired — re-check"), not a retry loop.
        if (e && e.status === 404) { releaseOwn(); if (onDone) onDone({ status: 'expired', error: e.message }); return }
      }
      if (tries >= maxTries) { releaseOwn(); if (onDone) onDone({ status: 'timeout' }) }
    }
    handle = setInterval(tick, interval)
    ref.current = handle
  }
  function stopBoundedPoll(ref) {
    if (ref.current) { clearInterval(ref.current); ref.current = null }
  }

  // ── #1728 Slice 3 (Task 16/17): Memory-sources handlers ──
  function setRowError(row, msg) { setMemoryErrors((e) => ({ ...e, [row]: msg })) }

  // ── #1845: load the connected org's repo names for the scope selectors ──
  async function loadRepos() {
    // #1893 (code-review P1): pin the SELECTED team (see refreshOnboarding).
    const _teamAtCall = orgIdRef.current
    try {
      const res = await api(`/v1/onboarding/github/repos${onboardingTeamQ()}`, { useSession: true })
      if (orgIdRef.current !== _teamAtCall) return  // stale switch response
      setReposList(res && Array.isArray(res.repos) ? res.repos : [])
      // #1893 (code-review P1): a server-side resolve failure returns 200
      // with an EMPTY list + resolve_error:true (never a 500) — that is
      // NOT evidence of an empty org and must gate hydration exactly like
      // a transport failure (pruning on it would clobber the stored scope).
      setReposLoadFailed(!!(res && res.resolve_error))
    } catch {
      if (orgIdRef.current !== _teamAtCall) return
      setReposList([])  // best-effort — the selector still shows "All repos"
      setReposLoadFailed(true)
    } finally {
      if (orgIdRef.current === _teamAtCall) setReposLoaded(true)
    }
  }
  // #1845: lazily load a repo's branch list for the docs per-repo branch
  // picker. Best-effort — a failure leaves the picker on its default
  // option. Review P2-4: also records the API-reported default_branch so
  // the default option is labeled truthfully for repos whose default is
  // neither main nor master.
  async function loadBranches(repo) {
    if (Object.prototype.hasOwnProperty.call(branchLists, repo)) return  // already loaded
    // #3687: declared at FUNCTION scope (mirrors loadRepos) so the `catch` below
    // can read it. A try-scoped binding is not in scope in the catch, so every
    // failed branch load threw ReferenceError instead of degrading to the
    // best-effort empty list.
    const _teamAtCall = orgIdRef.current
    try {
      const q = encodeURIComponent(repo)
      // #1893 (code-review P1): pin the SELECTED team (see refreshOnboarding).
      // The URL already carries ?repo= — join org_id with & (a second `?`
      // would corrupt the repo value and silently unpin the team).
      const res = await api(`/v1/onboarding/github/branches?repo=${q}${onboardingTeamQ('&')}`, { useSession: true })
      if (orgIdRef.current !== _teamAtCall) return  // stale switch response
      const branches = res && Array.isArray(res.branches) ? res.branches : []
      const defaultBranch = (res && res.default_branch) || ''
      setBranchLists((prev) => ({ ...prev, [repo]: { branches, defaultBranch } }))
    } catch {
      if (orgIdRef.current !== _teamAtCall) return
      setBranchLists((prev) => ({ ...prev, [repo]: { branches: [], defaultBranch: '' } }))
    }
  }
  // review P2-4: once a repo's branches + default load, seed the picker's
  // branch choice to the API default ('' = server main/master fallback) so
  // a repo whose default is neither main nor master indexes the right
  // branch out of the box.
  React.useEffect(() => {
    // #1893 (review P3): compute from the closure (docsScope is a dep) and
    // persist from the EFFECT BODY — never inside the state updater (React
    // purity: StrictMode double-invokes updaters, and updaters can run during
    // render-phase eager evaluation).
    let changed = false
    const branches = { ...docsScope.branches }
    docsScope.repos.forEach((r) => {
      if (!Object.prototype.hasOwnProperty.call(branchLists, r)) return
      const info = branchLists[r]
      // #1893: a persisted branch that no longer exists on GitHub must
      // not stick a blank picker + fail the docs job. Runs BEFORE the
      // default fill so a reset lands on the repo's API default option
      // (deterministic — the fill is skipped for a truthy stale branch;
      // '' and 'all' are always-valid markers). Idempotent guard: if the
      // API default itself is not among the options, the heal target is
      // already set — stop (no re-trigger loop under the docsScope dep).
      if (shouldResetBranch(branches[r], info)) {
        const heal = info.defaultBranch || ''
        if (branches[r] !== heal) {
          branches[r] = heal
          changed = true
        }
      }
      if (info && info.defaultBranch && !branches[r]) {
        branches[r] = info.defaultBranch
        changed = true
      }
    })
    if (!changed) return
    const next = { ...docsScope, branches }
    // code-review P2: mirror the ref — the hydration touched-branch
    // serializes docsScopeRef.current (never the effect closure), so a
    // healed/reset value must be visible there or a team-switch persist
    // could re-persist the stale branch it just healed.
    docsScopeRef.current = next
    setDocsScope(next)
    // #1893 (code-review P2): persist the healed value so the server
    // converges — a stale persisted branch would otherwise re-hydrate +
    // re-heal on every session (UI-only fix; the stored value never
    // converges until the next manual docs toggle). Gated on the persist
    // gate (post-hydration) so the un-seeded default is never written.
    if (shouldPersist(scopeReadyRef.current)) {
      persistScope({ github_docs_scope: serializeDocsScope(next) })
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [branchLists, docsScope])
  // Load once when the team is connected (re-connect/rotation re-loads via the
  // connected-flip guard below). reposLoaded marks the attempt so a failed load
  // doesn't retry on every render.
  const githubConnected = !!(onboarding && onboarding.github_connected)
  const prevConnectedRef = React.useRef(false)
  React.useEffect(() => {
    if (githubConnected && (!reposLoaded || reposLoadFailed || (githubConnected && !prevConnectedRef.current))) {
      loadRepos()
    }
    prevConnectedRef.current = githubConnected
    // #1893 (code-review P2, round-4): currentOrgId in deps — a team switch
    // while the PREVIOUS team's repos fetch is in-flight leaves the reset in
    // switchTeam a no-op (reposLoaded/reposLoadFailed already false) and the
    // stale response is dropped by the identity guard, so without the team dep
    // the effect never re-fires and the NEW team's selectors stay empty (every
    // toggle silently fails to persist). The team dep re-fires loadRepos with
    // orgIdRef already updated to the new team; githubConnected (stale until
    // refreshOnboarding resolves) keeps the transient fetch gated to the
    // connected surface, and the _teamAtCall guard drops any stale response.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [githubConnected, reposLoaded, reposLoadFailed, currentOrgId])
  // #1893 (code-review P2): a repos-fetch failure must not permanently close
  // the persist gate — once onboarding resolves, the user's REAL toggles
  // should still persist (only PRUNING stays gated on reposLoadFailed via
  // shouldHydrate; a failed fetch is never evidence of an empty org). The
  // connected-flip effect above retries loadRepos when reposLoadFailed flips
  // (bounded: one extra attempt per flip — a second consecutive failure
  // leaves both flags unchanged, so no re-render/no loop). Hydration re-arms
  // on the next successful fetch (reload or reconnect also re-attempts).
  React.useEffect(() => {
    // #1893 (code-review P2): gate the reopen on the switch-stale flag too —
    // during a team switch, onboarding is still the OLD team's object and
    // opening the persist gate would persist a selection built against the
    // un-seeded default under the NEW team's id.
    if (onboarding && currentOrgId && reposLoadFailed && !scopeReadyRef.current && !onboardingStaleRef.current) {
      scopeReadyRef.current = true
    }
  }, [onboarding, currentOrgId, reposLoadFailed]) // eslint-disable-line react-hooks/exhaustive-deps

  // #14907: ONE control, ONE request. The harness step's recording switch decides
  // both halves of the same decision — whether sessions are recorded at all
  // (`session_recording`, the Organization-level off-switch) and whether a
  // recorded session is EXTRACTED into memory (`capture_extract`). Sending them
  // as one PATCH means the page can never show a half-applied state after a
  // network error, and the user is never asked the same question twice.
  async function toggleSessionRecordingAndExtract(next) {
    if (memoryBusy) return
    setMemoryBusy('sessions')
    setRowError('sessions', '')
    try {
      await api(`/v1/onboarding/state${onboardingTeamQ()}`, { method: 'PATCH', useSession: true,
        body: JSON.stringify({ session_recording: next, capture_extract: next }) })
      await refreshOnboarding()
    } catch (e) {
      setRowError('sessions', (e && e.message) || 'Could not update session capture — try again.')
    } finally {
      setMemoryBusy('')
    }
  }

  async function toggleSessionRecording(next) {
    if (memoryBusy) return
    setMemoryBusy('sessions')
    setRowError('sessions', '')
    try {
      // #1927: session_recording is the off-switch (default ON) — the toggle
      // writes the flag only (the re-ask machinery it used to feed is gone).
      // PATCH MERGE: no read-modify-write, no stale reads.
      await api(`/v1/onboarding/state${onboardingTeamQ()}`, { method: 'PATCH', useSession: true,
        body: JSON.stringify({ session_recording: next }) })
      await refreshOnboarding()
    } catch (e) {
      setRowError('sessions', (e && e.message) || 'Could not update session capture — try again.')
    } finally {
      setMemoryBusy('')
    }
  }

  async function toggleCaptureExtract(next) {
    if (memoryBusy) return
    setMemoryBusy('extract')
    setRowError('extract', '')
    try {
      // #4258: extraction into memory is a per-org USER setting (default ON,
      // #3892 owner ruling). Off = the capture stores its turns but skips the
      // LLM extraction into memory points. PATCH MERGE: no read-modify-write,
      // no stale reads — the SAME endpoint the recording toggle uses.
      await api(`/v1/onboarding/state${onboardingTeamQ()}`, { method: 'PATCH', useSession: true,
        body: JSON.stringify({ capture_extract: next }) })
      await refreshOnboarding()
    } catch (e) {
      setRowError('extract', (e && e.message) || 'Could not update extraction — try again.')
    } finally {
      setMemoryBusy('')
    }
  }

  async function toggleAutoInject(next) {
    if (memoryBusy) return
    const _teamAtCall = currentOrgId
    setMemoryBusy('auto_inject')
    setRowError('auto_inject', '')
    try {
      // #15816: Organization ceiling for automatic memory injection (default ON).
      // Owner/admin-gated server-side; Org-OFF overrides per-graph overrides.
      await api(`/v1/onboarding/state${onboardingTeamQ()}`, { method: 'PATCH', useSession: true,
        body: JSON.stringify({ auto_inject: next }) })
      if (orgIdRef.current !== _teamAtCall) return
      setTeam((t) => (t ? { ...t, auto_inject: next } : t))
      await refreshOnboarding()
    } catch (e) {
      if (orgIdRef.current !== _teamAtCall) return
      setRowError('auto_inject', (e && e.message) || 'Could not update automatic memory injection — try again.')
    } finally {
      setMemoryBusy((b) => (b === 'auto_inject' ? '' : b))
    }
  }

  // #1924: one PATCH helper for the per-source ENABLE intents — the four call
  // sites (2 sources × on/off) differ only in key, value and error copy. It
  // writes the ENABLE flag only; the GitHub CONNECTION (github_connected) is
  // never touched here, which is the whole point of #1924.
  async function setSourceEnabled(key, enabled, row, message) {
    setMemoryBusy(row)
    setRowError(row, '')
    try {
      await api(`/v1/onboarding/state${onboardingTeamQ()}`, { method: 'PATCH', useSession: true,
        body: JSON.stringify({ [key]: enabled }) })
      await refreshOnboarding()
      return true
    } catch (e) {
      setRowError(row, (e && e.message) || message)
      return false
    } finally {
      setMemoryBusy('')
    }
  }

  // #1924: the off-toggle writes the per-source ENABLE intent
  // (`issues_enabled`) — NEVER `github_connected`. Flipping the connection
  // flag was a full GitHub disconnect: it also killed the docs source, and
  // re-enabling forced a fresh OAuth round-trip just to hide issues.
  async function toggleIssues(next) {
    if (memoryBusy) return
    if (!next) {
      // #1926: stop the in-flight re-index FIRST and invalidate its callbacks
      // (an interval tick already past its await would otherwise still apply),
      // then clear the job — so no "Indexing complete" can render for a source
      // the user just turned off.
      indexJobIdRef.current = null
      stopBoundedPoll(indexPollRef)
      setIndexJob(null)
      setIssuesWantOn(false)
      await setSourceEnabled('issues_enabled', false, 'issues',
        'Could not update GitHub Issues — try again.')
      return
    }
    // ON: clear any persisted off-intent first, so the switch, the row and the
    // server never disagree about what the user asked for.
    if (onboarding && onboarding.issues_enabled === false) {
      const ok = await setSourceEnabled('issues_enabled', true, 'issues',
        'Could not update GitHub Issues — try again.')
      if (!ok) return
    }
    if (onboarding && onboarding.github_connected) {
      // already connected → re-poll the diff (in-flight single-flight reuse)
      reindexGithub()
    } else {
      // on-but-not-connected: the row renders the inline Connect CTA
      setIssuesWantOn(true)
    }
  }

  // #1924: docs is an independent source — its own enable intent, and an off
  // path that did not exist before this change (the switch was terminal once
  // indexed, so docs could never be turned off).
  async function toggleDocs(next) {
    if (memoryBusy) return
    if (!next) {
      // #1926 (sibling of the issues fix): stop the in-flight docs index poll
      // and invalidate its callbacks so no stale completion report renders.
      docsJobIdRef.current = null
      stopBoundedPoll(docsPollRef)
      setDocsJob(null)
      setDocsWantOn(false)
      await setSourceEnabled('docs_enabled', false, 'docs',
        'Could not update GitHub Docs — try again.')
      return
    }
    if (onboarding && onboarding.docs_enabled === false) {
      const ok = await setSourceEnabled('docs_enabled', true, 'docs',
        'Could not update GitHub Docs — try again.')
      if (!ok) return
    }
    // #1835/#1894: toggle-on reveals the explicit Index-docs action (T1-P7) —
    // the user presses it to run the job (auto-running would surprise); the
    // row already shows the action button when docsWantOn.
    setDocsWantOn(true)
  }

  async function reindexGithub() {
    if (indexBusy) return
    if (issuesScope && issuesScope.mode === 'selected' && issuesScope.repos.length === 0) return
    setIndexBusy(true)
    setRowError('issues', '')
    setIndexJob({ status: 'starting' })
    try {
      // #1845: send the selected repo scope (list of SHORT names) — empty =
      // all repos (org-wide diff).
      const body = buildIssuesJobBody(issuesScope)
      const res = await api(`/v1/index/github/re-poll${onboardingTeamQ()}`, { method: 'POST', useSession: true,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body) })
      const jobId = res && res.job_id
      if (!jobId) throw new Error('index job did not return a job id')
      setIndexJob({ status: 'started', job_id: jobId })
      // #1926: bind the LIVE job id before the poll starts. A tick from a
      // superseded job — or one that lands after the off-toggle nulled this —
      // reads it and drops out instead of reporting a completion.
      indexJobIdRef.current = jobId
      startBoundedPoll(indexPollRef, {
        url: `/v1/index/github/${jobId}`,
        isTerminal: (j) => j && (j.status === 'completed' || j.status === 'failed'),
        // #1926: the poll's single stale guard — all of its onStatus/onDone
        // paths check this, so a superseded job (and a completion that lands
        // after the off-toggle) applies nothing.
        isStale: () => indexJobIdRef.current !== jobId,
        onStatus: setIndexJob,
        // #1894: refresh onboarding state on terminal so the newly-stamped
        // github_indexed_at appears WITHOUT a manual reload.
        onDone: (job) => { setIndexJob(job); refreshOnboarding().catch(() => {}) },
        // #1894: docs re-index ≈90s is tight at the 40×3s default; index
        // jobs report live progress, so give them a 300s window (bounded).
        maxTries: 100,
      })
    } catch (e) {
      setRowError('issues', (e && e.message) || 'Could not start GitHub Issues sync — try again.')
      setIndexJob(null)
    } finally {
      setIndexBusy(false)
    }
  }

  // #17319 (Wave 4A): persist the per-repo target-graph map (owner/admin).
  async function updateGithubRepoRouting(nextMap) {
    const _teamAtCall = orgIdRef.current
    const res = await api(`/v1/onboarding/github/repo-routing${onboardingTeamQ()}`, {
      method: 'PUT',
      useSession: true,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ github_repo_graph_map: nextMap }),
    })
    if (orgIdRef.current !== _teamAtCall) return res
    await refreshOnboarding()
    return res
  }

  async function indexDocs() {
    if (docsBusy) return
    if (docsScope && docsScope.mode === 'selected' && docsScope.repos.length === 0) return
    setDocsBusy(true)
    setRowError('docs', '')
    setDocsJob({ status: 'starting' })
    try {
      let org
      try {
        const gs = await api(`/v1/onboarding/github/status${onboardingTeamQ()}`, { useSession: true })
        org = gs && gs.org
      } catch { /* org stays undefined — the server 400s "org is required" and the row error surfaces it */ }
      // #1845: per-repo scope list — each selected repo carries its own
      // branch ('' = default main/master fallback, 'all' = every branch).
      // Empty repos = ALL repos (org-wide, default branch). #1893: pure
      // builder (sourceScope.js) — omit-empty contract node-tested.
      const payload = buildDocsJobBody(docsScope, org)
      const res = await api(`/v1/index/docs${onboardingTeamQ()}`, { method: 'POST', useSession: true,
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload) })
      const jobId = res && res.job_id
      if (!jobId) throw new Error('docs job did not return a job id')
      setDocsJob({ status: 'started', job_id: jobId })
      // #1926: same live-id guard as the github re-poll (see reindexGithub).
      docsJobIdRef.current = jobId
      startBoundedPoll(docsPollRef, {
        url: `/v1/index/docs/${jobId}`,
        isTerminal: (j) => j && (j.status === 'completed' || j.status === 'failed'),
        // #1926: same single stale guard as the github re-poll.
        isStale: () => docsJobIdRef.current !== jobId,
        onStatus: setDocsJob,
        // #1894: refresh onboarding state on terminal so the newly-stamped
        // github_docs_indexed_at appears WITHOUT a manual reload.
        onDone: (job) => { setDocsJob(job); refreshOnboarding().catch(() => {}) },
        // #1894: 300s bounded window for live-progress index jobs.
        maxTries: 100,
      })
    } catch (e) {
      setRowError('docs', (e && e.message) || 'Could not start GitHub Docs sync — try again.')
      setDocsJob(null)
    } finally {
      setDocsBusy(false)
    }
  }

  // #1927: the misled-user re-ask (YES / NO answer pane) was removed with the
  // consent gate — session recording is default-ON and ToS-covered, so there
  // is no exactly-once gate and no answer path.
  async function wizardConnectGithub() {
    setWizardGithub((g) => ({ ...g, busy: true }))
    setRowError('issues', '')
    try {
      const res = await api(`/v1/onboarding/github/connect${onboardingTeamQ()}`, { method: 'POST', useSession: true })
      const authUrl = (res && (res.auth_url || res.authorize_url)) || null
      if (!authUrl) { setWizardGithub((g) => ({ ...g, busy: false })); return }
      const win = window.open(authUrl, '_blank')
      if (!win) {
        // Popup blocked — no poll to run; reset immediately (review P1).
        setWizardGithub((g) => ({ ...g, busy: false }))
        setRowError('issues', 'Popup blocked — allow popups for app.premiselabs.co and try again.')
        return
      }
      // Poll status until the OAuth round trip completes (the callback
      // redirects to welcome.html, not here). Bounded (tries + terminal
      // short-circuit, handle in a ref, per-team guard) — the old 120s
      // dangling setTimeout is gone.
      startBoundedPoll(wizardGithubPollRef, {
        url: `/v1/onboarding/github/status${onboardingTeamQ()}`,
        isTerminal: (st) => st && st.connected,
        onStatus: (st) => {
          if (st && st.connected) {
            setWizardGithub({ connected: true, repos: st.repos_count, busy: false, org: st.org })
          }
        },
        onDone: (st) => {
          setWizardGithub((g) => ({ ...g, busy: false }))
          if (st && st.connected) {
            setIssuesWantOn(true)
            // #1924: connecting from the Issues row is an explicit "bring
            // issues in" — clear any stale off-intent in the same write so the
            // source cannot come back up disabled.
            api(`/v1/onboarding/state${onboardingTeamQ()}`, { method: 'PATCH', useSession: true,
              body: JSON.stringify({ github_connected: true, issues_enabled: true }) }).catch(() => {})
            refreshOnboarding().catch(() => {})
            // connected+indexing: the OAuth callback auto-enqueues the
            // first run — surface it via the re-poll (single-flight reuse
            // returns the in-flight job).
            reindexGithub()
          } else {
            setRowError('issues', "GitHub connect didn't finish — check that you authorized the app, then try again.")
          }
        },
      })
    } catch (e) {
      stopGithubPoll()
      setWizardGithub((g) => ({ ...g, busy: false }))
      setRowError('issues', (e && e.message) || 'Could not start GitHub connect.')
    }
  }

  // #1680: returning users reopen the wizard via the Setup nav — the seed
  // inputs aren't prefilled by the first-timer provisioning path, so derive
  // the defaults from the session when the seed step is first entered
  // (ONCE — a deliberate clear + Back/Next must not re-populate).
  // #1997 (W1): the seed step is ARCHIVED — this effect must not fire on the
  // live data-sources step (#3513 renumbered it to index 3; it was
  // connect-consent before); gate it on LEGACY_WIZARD_ARCHIVED so the A0
  // rollback path stays clean (review P2).
  const seedPrefilledRef = React.useRef(false)
  React.useEffect(() => {
    if (!LEGACY_WIZARD_ARCHIVED) return
    if (wizardStep === 3 && !seedPrefilledRef.current && !wizardSubject) {
      seedPrefilledRef.current = true
      const meta = sessionMetaRef.current || {}
      const s = meta.display_name || (meta.email ? meta.email.split('@')[0] : '') || 'me'
      setWizardSubject(s)
      setWizardProject(welcomeOrgName || currentOrgName || 'my-project')
    }
  }, [wizardStep]) // eslint-disable-line react-hooks/exhaustive-deps

  async function wizardSeedGraph() {
    setWizardSeeding(true)
    setWizardSeedError('')  // #1907: a retry must not keep showing the stale error
    try {
      // #1660/ontology: the STATE sample — the user's Subject + their
      // Project as the first graph entities, wired by a statement Point
      // (aboutObject on the project). Idempotent server-side.
      const subjectName = (wizardSubject || 'me').trim() || 'me'
      const projectName = (wizardProject || 'my-project').trim() || 'my-project'
      const subj = await api('/v1/subjects', { method: 'POST', useSession: true,
        body: JSON.stringify({ name: subjectName, subjectKind: 'person' }) })
      const proj = await api('/v1/objects', { method: 'POST', useSession: true,
        body: JSON.stringify({ name: projectName, objectKind: 'project', status: 'in_progress' }) })
      const p = await api('/v1/points', { method: 'POST', useSession: true,
        body: JSON.stringify({ content: `${subjectName} is building ${projectName}`, kind: 'statement',
                               about_object: proj.id, tags: ['onboarding'], dedup: true }) })
      setWizardSeedDone(!!(subj && subj.id && proj && proj.id && p && p.id))
      // #1906: the seeded point must land on the Overview without waiting
      // for reload — team.point_count was captured at provisioning (0).
      // Load-bearing for the header-exit race ('Open my dashboard →' is
      // available on every wizard step): finishWelcomeLoads' refreshTeam
      // can snapshot 0 while the seed commit is in flight; this post-seed
      // refire lands the correct count. Bump the refresh seq so any
      // in-flight pre-seed team response is dropped (code-review P2).
      teamRefreshSeqRef.current += 1
      refreshTeam('', undefined, teamRefreshSeqRef.current).catch(() => {})
      // #1691: reflect the subject in the account username (display_name)
      // — best-effort; the graph Subject is the source of truth.
      if (subj && subj.id) {
        // #4054: best-effort display-name mirror (`PATCH /api/profile`). The
        // graph Subject is the source of truth, so a failure here is non-fatal.
        fetch(`${API_BASE}/profile`, {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ displayName: subjectName }),
        }).catch(() => {})
      }
      setWizardSeeding(false)
    } catch (e) {
      setWizardSeeding(false)
      // #1907: the global error banner is invisible in welcome mode — render
      // the failure inline in the seed step instead (button re-enables → retry).
      setWizardSeedError((e && e.message) || 'Could not seed your graph — try again.')
    }
  }

  // #1842 P1 (re-review): the post-welcome load sequence, shared by
  // wizardComplete AND the welcome header's "Open my dashboard →" button
  // (which previously only setWelcomeMode(false), bypassing the loads —
  // currentOrgId stayed null, the currentOrgId effect never fired
  // loadMembers/loadGraphs, and Graphs/Users/Backups shimmered forever on
  // the first-timer path). loadTeams' Round-8 fallback pins currentOrgId
  // (firing that effect); AWAIT it first so loadBackups' staleness guard
  // (orgIdRef at call time) matches, then load the key-scoped backups with
  // the just-revealed key. Idempotent: the Round-8 pin guards on
  // orgIdRef.current, so a call when currentOrgId is already set never
  // re-fires the currentOrgId effect (no duplicated members/graphs loads);
  const liveRouteRef = React.useRef(null)
  liveRouteRef.current = {
    tab,
    accessSubTab,
    settingsSection,
    profileSection,
    mapRoute,
    welcomeMode,
  }

  function currentRouteHash(tabOverride) {
    const targetTab = tabOverride || tab
    if (tabOverride && tabOverride !== tab) {
      const norm = normalizeNavTarget(tabOverride)
      return norm ? buildDashboardHash(norm) : `#/${tabOverride}`
    }
    if (targetTab === 'map' && mapRoute) {
      return buildMapHash(mapRoute)
    }
    return buildDashboardHash({
      tab: targetTab,
      accessSubTab,
      settingsSection,
      profileSection,
      knowledgeSources: targetTab === 'map' && mapRoute?.kind === 'sources',
    })
  }

  // the setTeams refresh + loadBackups re-fetch are harmless.
  async function finishWelcomeLoads(tabOverride) {
    const startHash = typeof window !== 'undefined' ? window.location.hash : ''
    const expectedNorm = tabOverride ? normalizeNavTarget(tabOverride) : null
    const expectedTab = expectedNorm?.tab || tabOverride || tab
    const expectedAccessSubTab = expectedNorm?.accessSubTab || accessSubTab
    const expectedSettingsSection = expectedNorm?.settingsSection || settingsSection
    const expectedProfileSection = expectedNorm?.profileSection || profileSection
    await loadTeams().catch(() => {})
    loadBackups('').catch(() => {})
    // #1906: the first-timer path never ran loadAll (keys+sessions) — the
    // Overview 'API Keys' card stayed 0 until reload. loadTeams just
    // pinned currentOrgId (Round-8), so loadAll's ?org_id= targets the
    // new team. Fire-and-forget like completeLogin's card loads; each
    // loader carries its own staleness guard.
    loadAll('').catch(() => {})
    // #1906: refetch the team so the memory-count cards (Overview digest +
    // Billing 'Memories') reflect
    // the seeded graph — team.point_count was captured at provisioning
    // (pre-seed, 0). Also covers the header-exit-without-seed case (0
    // stays 0 — honest).
    // Pass the current refresh seq: if a seed refire bumps it mid-flight,
    // this pre-seed response is dropped (it must not clobber the count).
    refreshTeam('', undefined, teamRefreshSeqRef.current).catch(() => {})
    // #2528 / #17585: sync the URL hash to the canonical target route — exits
    // from welcome preserve active sub-sections (#/settings/billing,
    // #/access/agents, #/map/sources) instead of truncating to #/<tab>, while
    // never overwriting navigation that happened while loadTeams() was in flight.
    const curRoute = liveRouteRef.current
    const routeUnchanged = Boolean(
      curRoute
      && !curRoute.welcomeMode
      && curRoute.tab === expectedTab
      && curRoute.accessSubTab === expectedAccessSubTab
      && curRoute.settingsSection === expectedSettingsSection
      && curRoute.profileSection === expectedProfileSection,
    )
    const tabToUse = tabOverride || tab
    const targetHash = currentRouteHash(tabOverride)
    if (!routeUnchanged || (typeof window !== 'undefined' && window.location.hash !== startHash)) {
      // User navigated or re-entered Setup while finishWelcomeLoads was in flight.
    } else if (tabToUse === 'map' && parseMapHash(window.location.hash)) {
      // Preserve map deep-link route on post-setup exit.
    } else if (window.location.hash !== targetHash) {
      window.history.replaceState({ tab: tabToUse }, '', targetHash)
    }
    // #1847/#2323 (Option B): re-fire the onboarding-state load NOW that the
    // team exists — the mount-time refreshOnboarding() fired BEFORE the
    // org-create submit provisioned the team (name-first, tenant-provision)
    // and 403'd 'No team membership' for first-timers, leaving the Overview
    // MemorySources panel on its error card until reload. The team now
    // exists → this fetch succeeds → the toggles render on the first view.
    await refreshOnboarding().catch(() => {})
  }

  // #14907: the last page's second control. "Open Setup guide" is the SAME exit
  // as "Go to dashboard" (same state cleanup, same single place) but it LANDS on
  // Settings, where the served steps and the resume path live. Implemented as a
  // one-argument form rather than a second copy of the 30-line cleanup, and
  // called with an explicit target so a click event can never be read as a tab.
  //
  // Only the archived wizard exits here. The live map link leaves setup open.
  async function wizardComplete(targetTab) {
    // #14907: one exit, two destinations. `onClick={wizardComplete}` hands this
    // function the click EVENT, so the guard is `typeof` rather than a default
    // parameter (a default only fills `undefined`, and an event would have
    // become the tab name).
    const destination = typeof targetTab === 'string' ? targetTab : tab
    setWizardDone(true)
    setWizardPaused(false)
    // #2195/#2246 (durable connect key): the done step ends the connect flow —
    // the minted/pasted durable plaintext was shown once in the command; drop
    // it so a later re-entry re-gates (a revoked/regenerated key never
    // re-embeds stale). Nothing persists — the browser never holds the key
    // (#2246): this clears the wizard's in-memory shown-once state.
    setWizardDurableKey('')
    setWizardDurablePaste('')
    setWizardDurableError('')
    // review cycle 5 (item 8): the wizard's OWN mint-402 flag must not out-live
    // the wizard — an owner who hit the cap, left, and re-entered without a
    // fresh mint attempt permanently lost the fresh-key clause.
    setWizardDurableCapped(false)
    setWizardShowPaste(false)    // #2361 review-r2: welcomeKey is the first-timer provisioned plaintext
    // #2710: the wizard never owns the shared key-create modal — clear any
    // queued flag on the way out so it cannot surface on the dashboard. The two
    // paths that clear it are this one (wizardComplete) and the welcome header's
    // "Open my dashboard →" escape. The wizard's other `setWelcomeMode(false)`
    // sites (the build fork's "Manage API keys →" and the archived legacy
    // tree's escapes) do not — harmless today because the wizard has no
    // `setKeyModalOpen(true)` call site left at all (pinned by
    // wizardConnectTripwire.test.js), so nothing can queue it in the first
    // place. Belt-and-braces, deliberately not extended (code-review P2).
    setKeyModalOpen(false)
    setKeyModalStage('form')
    // (owner-only by construction — members never mint) — drop it here too so
    // a later resume re-gates to the rows-aware copy instead of re-showing a
    // 'shown once' key under a fresh 'shown once' disclosure.
    setWelcomeKey('')
    // #1997 (W1): the legacy jsonb completion write is REMOVED — the done
    // step hands off to the graph (accept-and-drop makes a client PATCH
    // inert on node-present orgs; the node's fork-aware gate owns
    // onboarding_complete). The wire follows the node.
    window.history.replaceState({}, '', '#/' + destination)
    setWelcomeMode(false)
    if (destination !== tab) setTab(destination)
    // #1842 P1-1: the first-timer flow (org-create provision → welcome
    // wizard → wizardComplete) never ran loadTeams/loadBackups — those fired
    // only in completeLogin/switchTeam (returning users). currentOrgId
    // stayed null → the currentOrgId effect never fired loadMembers/
    // loadGraphs → Graphs/
    // Users/Backups shimmered forever after "Open my dashboard →".
    await finishWelcomeLoads(destination)
  }

  // #1566: in-app first-time provisioning (ported from welcome.html).
  // #3501/#4054: the call rides the same-origin BFF (`POST /api/provision`).
  // The route resolves the `__Host-session` cookie, mints the access token
  // SERVER-side, and attaches it to the `tenant-provision` Edge Function call —
  // for the BFF session the browser holds, reads, and sends no token. The Edge
  // Function's 201 body carries the fresh org + its one-time plaintext key,
  // revealed here once and shown in the welcome card (#1082: the key never
  // leaves the app origin).
  async function provisionInApp(session, orgName = '') {
    setWelcomeProvisioning(true)
    setWelcomeProvisionError('')
    // #1082 double-provision guard (fail-closed, mirrors welcome.html's
    // claimStatusGuard): a tt_claim_pending marker means a claimable anon
    // team may exist — never mint a stray team over it.
    if (/(?:^|; )tt_claim_pending=/.test(document.cookie)) {
      // #1566 (code-review P2): the guard must NOT dead-end — offer the
      // claim card (the welcome.html 'Go claim my team' pattern).
      setWelcomeProvisionError(
        'You have an anonymous organization waiting to be claimed — attach your ' +
        'GitHub or Google identity to claim it (same key, same graph).')
      return { routedAway: true }
    }
    // #2323 (code-review P2): use the LIVE identity. The org-create submit can
    // happen long after mount (an onboarding tab left open past expiry), so the
    // mount-captured profile is re-read from the BFF before provisioning. A 503
    // (unavailable) keeps the captured profile — retryable, never a sign-out —
    // and the server still owns the identity match (#802).
    let profile = (session && session.user) || null
    const live = await readSession()
    if (live.kind === 'signed-in') profile = live.user
    const userId = (profile && profile.id) || ''
    const email = (profile && profile.email) || ''
    const displayName = (profile && profile.displayName) || ''
    if (!userId) {
      // No identity to provision for. Do NOT bounce: a missing profile is an
      // error card, not evidence the session ended (the mount gate owns that
      // decision, and a store fault must never redirect — #3485).
      setWelcomeProvisionError('Could not read your session — reload to try again.')
      return null
    }
    // The BFF route forwards this body verbatim to `tenant-provision`, whose
    // own validation (#802 identity match, #2323 org_name, #1111 type guard)
    // stays the single authority on the payload.
    const callProvision = () => fetch(`${API_BASE}/provision`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      credentials: 'same-origin',
      body: JSON.stringify({
        user_id: userId,
        email,
        ...(displayName ? { display_name: displayName } : {}),
        // #2323 (Option B): name-first — the wizard-typed org name. The
        // edge fn validates it (same regex as the server) and falls back to
        // display-name derivation when absent (older callers).
        ...(orgName ? { org_name: orgName } : {}),
      }),
    })
    // Attempt 1 + exactly ONE retry (a second mint = a second team).
    let response = null
    for (let attempt = 0; attempt < 2; attempt++) {
      try { response = await callProvision() } catch { response = null }
      if (response && response.ok) break
      if (attempt === 0) await new Promise(r => setTimeout(r, 1000))
    }
    if (response && response.status === 401) {
      // #1511 semantic, ported: the BFF's OWN 401 means — and only ever means —
      // "not signed in", so welcome must never render for unauthenticated
      // users. Leave for /auth. (A store fault is 503 and is
      // deliberately NOT handled here: it shows, it never redirects — #3485.)
      // #1860 (P3-5): preserve the search params — /auth's OAuth-error
      // banner reads ?error=... #1909: an error FRAGMENT rides along too.
      savePendingMapHash(window.location.hash)
      bounceToAuth(window.location.search, oauthErrorHash())
      return { routedAway: true }
    }
    if (response && response.ok) {
      // The Edge Function committed the org + key before answering, and its 201
      // body carries the one-time plaintext — `{org_id, org_name, api_key,
      // graph_name}`. The server-held token never rides the response, so this is
      // the reveal: shown once, in memory only (#1082/A13).
      try {
        const body = await response.json()
        // #8225: gate on `org_name`, the field that proves the org committed,
        // NOT on the plaintext leg. Gating on `api_key` reported a committed
        // org as "could not create your organization" whenever the key was
        // falsy (`''`, `null`, `undefined`, `0`, `false`). The key leg is read
        // through the SHARED predicate so every non-revealable shape (truthy
        // non-string/blank per #4370, and falsy) resolves to '' — the org
        // still advances, and the connect step re-gates on the durable ROWS
        // instead of embedding a non-key or throwing on `welcomeKey.startsWith`.
        if (body && body.org_name) {
          return { org_id: body.org_id, api_key: revealablePlaintext(body.api_key), org_name: body.org_name, graph_name: body.graph_name || '' }
        }
      } catch { /* unreadable body — fall through to the error card */ }
      return null
    }
    // Any other non-2xx (a genuine 4xx refusal or an upstream 5xx) falls to the
    // caller's error card. A 503 is NEVER turned into a redirect (#3485).
    return null
  }

  // #2167 (rule 1): the bootstrap-mint helper (mintSessionKey, four callers:
  // mount / switchTeam / switchTeam 401-re-mint / revokeKey re-mint) is
  // DELETED — the dashboard never auto-mints a 24h session credential; the
  // POST /v1/session/key endpoint + the recovery purpose stay for
  // non-dashboard consumers (selfhost keyless teams, SDK/CLI, and the
  // contract suites are untouched; the dashboard's own recovery-purpose
  // POSTer, recoverKey, was UI-dead and is deleted in #2246). The
  // mintTripwire.test.js static guard pins this.

  React.useEffect(() => {
    ;(async () => {
      try {
        // #1177: stash + strip ?invite_token= UNCONDITIONALLY (before the
        // session guard) so signed-out invitees don't leave the token in the
        // URL bar/history/server logs while they sign in. The accept fires
        // when a session materializes (see acceptStashedInvite below).
        const inviteTokenParam = new URLSearchParams(window.location.search).get('invite_token')
        if (inviteTokenParam) {
          try { sessionStorage.setItem(INVITE_TOKEN_STORAGE, inviteTokenParam) } catch { /* best-effort */ }
          window.history.replaceState({}, '', window.location.pathname + window.location.hash)
        }
        const stashedInvite = (() => {
          try { return sessionStorage.getItem(INVITE_TOKEN_STORAGE) || '' } catch { return '' }
        })()
        const acceptStashedInvite = async () => {
          if (!stashedInvite) return
          try {
            // #3501: same-origin proxy — the `__Host-session` cookie is the
            // credential, so this call takes NO token argument and builds no
            // Authorization header.
            const inviteRes = await fetch(`${API_BASE}/v1/invites/accept`, {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ token: stashedInvite }),
            })
            if (inviteRes.ok) {
              try { sessionStorage.removeItem(INVITE_TOKEN_STORAGE) } catch { /* best-effort */ }
              setBanner('Welcome to the organization! Your membership is active.')
              // #5254: the accept body carries the INVITED org (`{org_id, role}`
              // — hosted_api.accept_invite). Without selecting it here, the
              // mount's #1912 / Round-8 first-healthy pin owns orgIdRef, so a
              // user who is ALREADY a member of another org lands on that org
              // — NOT the one the invite link just added them to, while the
              // account-menu accept path (acceptPendingInvite) switched
              // correctly. Read the org and mirror that path (`await
              // loadTeams()` then `switchTeam(org_id)`, same order).
              let invitedOrgId = ''
              try {
                const accepted = await inviteRes.json()
                invitedOrgId = (accepted && accepted.org_id) || ''
              } catch { /* unreadable body — fall back to the first-healthy pin */ }
              // #2538: propagate the accepted invite to wizard state so
              // loadTeams fires and the welcomeHasOrg chain triggers the
              // dashboard route guard (invited users skip onboarding).
              const acceptedTeams = await loadTeams().catch(() => null)
              // Prefer the invited org only when it is PRESENT and NOT
              // SUSPENDED — the #1912 rule is not weakened (a suspended
              // membership never becomes the default). Skipped when the pin
              // already landed on it (the single-membership invitee, which
              // worked before this fix): switching then would only repeat the
              // mount's own loads. When the roster read itself fails
              // (`loadTeams` returns null — a transient fault, or a Round-12
              // sign-out) the invited org cannot be checked at all, so nothing
              // is selected and the mount's own pin stands: the fail-safe
              // direction, since a switch to an unverifiable org could select
              // a suspended one.
              const invited = Array.isArray(acceptedTeams)
                ? acceptedTeams.find((t) => t.org_id === invitedOrgId)
                : null
              if (invited && !invited.suspended_at && invitedOrgId !== orgIdRef.current) {
                switchTeam(invitedOrgId)
              }
            } else {
              let inviteMsg = `Could not accept invite (HTTP ${inviteRes.status}).`
              try {
                const b = await inviteRes.json()
                inviteMsg = apiErrorText(inviteRes.status, b) || inviteMsg
              } catch { /* non-JSON body */ }
              if (inviteRes.status !== 409) { // already a member — not an error worth a banner
                setBanner(inviteMsg)
              }
              try { sessionStorage.removeItem(INVITE_TOKEN_STORAGE) } catch { /* best-effort */ }
            }
          } catch (e) {
            setBanner((e && e.message) || 'Could not accept invite — try again.')
          }
        }

        // #3501/#4054: no client sign-in library to fail loading — the session
        // read below (`readSession`) is the only gate, and a transport failure
        // there is an `unavailable` outcome that renders the retry card instead
        // of the eternal "Redirecting…" shell (#3485).
        // #3501/#4054: the ONE session read. `/api/session` is same-origin and
        // the HttpOnly `__Host-session` cookie rides it — for the BFF session
        // the browser holds no token. 401 means signed out AND ONLY THAT; 503
        // means the store is unreachable and is RETRYABLE. `sessionGateAction`
        // owns that decision (pure, unit-tested in sessionGate.test.js):
        // collapsing 401 and 503 is exactly the #3485 login loop.
        const gate = await readSession()
        const action = sessionGateAction(gate, { claimIntent: claimIntentInFlight() })

        if (action === 'error') {
          // A store/provider fault (503) or a malformed 200. The session is
          // NOT known to be gone, so the user must NOT be signed out and MUST
          // NOT be bounced to /auth — render the retry card instead (#3485).
          setMountError(UNAVAILABLE_COPY)
          setAuthed(false)
          setChecking(false)
          return
        }

        if (action === 'bounce') {
          // #1511: no session, no claim intent → the dashboard never shows
          // auth UI. The origin-aware bounceToAuth is Back-proof.
          // #1224/#1566: OAuth state-expiry errors land as ?error=… (or,
          // #1909, as #error=… in the fragment) on the app origin now —
          // preserve the SEARCH and any ERROR fragment so /auth renders the
          // banner (never a live #access_token fragment: it must not be
          // re-ingested by the destination).
          savePendingMapHash(window.location.hash)
          bounceToAuth(window.location.search, oauthErrorHash())
          return
        }

        if (action === 'claim') {
          // Claim-intent: render the claim-paste screen (no session, no team).
          // #1909: a denied claim OAuth round-trip returns with
          // ?claim=1#error=… — surface the reason on the paste screen
          // (fragment params, not just search).
          const urlErr = oauthErrorParams()
          if (urlErr.error || urlErr.error_code) {
            const code = urlErr.error_code || ''
            const desc = urlErr.error_description || ''
            setClaimError(
              code === 'bad_oauth_state' || /state/i.test(desc)
                ? 'Your sign-in session expired while you were on the claim screen. Please try again.'
                : 'Sign-in failed' + (desc ? `: ${desc}` : '. Please try again.'))
          }
          setAuthMode('apikey')
          setChecking(false)
          return
        }

        // action === 'render': signed in. `gate.user` is the BFF profile shape
        // `{ id, email, displayName }` (functions/api/session.ts).
        const profile = gate.user
        sessionTokenRef.current = SESSION_PRESENT
        setSessionBooted(true)
        // #3501: `sessionMetaRef` is the seam every chrome consumer already
        // reads — map the BFF profile onto its existing shape here so no
        // downstream `session.user.*` access survives.
        sessionMetaRef.current = {
          id: profile.id || '',
          display_name: profile.displayName || '',
          email: profile.email || '',
        }
        // #2246 (ADR-010): session-authed users never hold an API key. The
        // legacy localStorage slot is residue now — never read, never probed;
        // purge it ONCE per session mount (the issue: "at most inert residue
        // that gets cleaned") and zero the apiKey state so no render path can
        // act on stored material. The anon/key-login claim branch returned
        // earlier (authMode 'apikey' at L2422) — this cleanup is session-only.
        try { localStorage.removeItem(KEY_STORAGE) } catch { /* best-effort */ }
        setApiKey('')
        apiKeyRef.current = ''
        // #1567: the session is valid — render the app chrome NOW and let the
        // mint + loads hydrate in the background (the multi-second
        // "Checking your session…" card is gone for session holders). The
        // #1559 error paths below setAuthed(false) so the error card still
        // replaces the chrome on failure.
        setAuthed(true)
        setChecking(false)
        // #3501/#4054: there is NO client-side session to observe —
        // `onAuthStateChange` could never fire again. Cross-tab/re-validation
        // now rides a `focus` listener (registered in its own effect below),
        // which re-reads `/api/session` and mirrors this state on a 401 while
        // explicitly doing NOTHING on a 503 (#3485).

        // #1082 (PR1): ?claim=1 claim-intent routing — the OAuth redirect
        // lands here with the pasted key in sessionStorage (same-tab PKCE).
        // POST /v1/claim BEFORE any provisioning: the welcome page's
        // Phase-2 mint is never reached (redirectTo targets the dashboard
        // claim route, NOT welcome.html), so the claimable anon team is
        // never orphaned by a stray mint.
        // #1177: signed-in invitee at mount → accept now.
        if (stashedInvite) {
          await acceptStashedInvite()
        }

        const claimParam = new URLSearchParams(window.location.search).get('claim')
        if (claimParam === '1') {
          let claimKeyStored = ''
          try { claimKeyStored = sessionStorage.getItem(CLAIM_KEY_STORAGE) || '' } catch { /* best-effort */ }
          // sessionStorage is same-tab/same-origin — the OAuth redirect
          // returns to this dashboard origin, so the key is always here.
          if (claimKeyStored.startsWith('tt_') && sessionTokenRef.current) {
            try {
              const claimRes = await performClaim(claimKeyStored)
              if (claimRes.ok) {
                try { sessionStorage.removeItem(CLAIM_KEY_STORAGE) } catch { /* best-effort */ }
                clearClaimPendingMarker()
                setClaimKey('')
                // Strip ?claim=1 so a reload doesn't re-claim.
                window.history.replaceState({}, '', window.location.pathname)
              } else {
                // #1719 (Task 6): render the dict message (never raw JSON)
                // and the unavailable copy for 5xx (control-plane outage).
                let claimMsg = `Claim failed (HTTP ${claimRes.status}).`
                try {
                  const b = await claimRes.json()
                  claimMsg = apiErrorText(claimRes.status, b) || claimMsg
                } catch { /* non-JSON body */ }
                setClaimError(claimMsg)
                // #1493: a FAILED claim must not leave the tt_claim_pending
                // marker behind — it would hijack the next /auth visit's
                // OAuth redirect + signed-in bounce to the claim route for
                // the full cookie TTL (up to 1h). Clear on failure/abandon.
                clearClaimPendingMarker()
                // #1511 (code-review r2, P2): strip the claim state so a
                // reload does NOT silently re-run the failed claim — the
                // error banner (authed shell) shows the message once.
                try { sessionStorage.removeItem(CLAIM_KEY_STORAGE) } catch { /* best-effort */ }
                window.history.replaceState({}, '', window.location.pathname)
              }
            } catch (e) {
              setClaimError((e && e.message) || 'Claim failed — try again.')
              clearClaimPendingMarker()
              try { sessionStorage.removeItem(CLAIM_KEY_STORAGE) } catch { /* best-effort */ }
              window.history.replaceState({}, '', window.location.pathname)
            }
          } else {
            // #1511 (code-review r2, P3): a valid session + ?claim=1 + NO
            // claim key = stale claim state (the /auth ANON-funnel gate can't
            // see the app-origin sessionStorage key, so it may bounce a
            // signed-in visitor here). Proceed silently — clear the markers
            // and strip the param; the claim-paste screen (pre-session) is
            // the only place 'Claim interrupted' makes sense.
            clearClaimPendingMarker()
            try { sessionStorage.removeItem(CLAIM_KEY_STORAGE) } catch { /* best-effort */ }
            window.history.replaceState({}, '', window.location.pathname)
          }
        }

        // List memberships up front so the mint targets a concrete team
        // (P1: multi-membership users cannot mint without org_id).
        let teamsList = []
        let teamsSuspendDetail = null
        try {
          const teamsRes = await fetch(`${API_BASE}/v1/organizations`)
          if (teamsRes.ok) {
            teamsList = await teamsRes.json()
          } else if (teamsRes.status === 403) {
            // #2167 (rule 9, F8 — round-2 reviewer P2): an ALL-suspended
            // membership set makes the server 403 the teams LIST itself
            // (list_my_teams raises the _suspended_detail() dict when every
            // membership is suspended — hosted_api.py). #2246 (ADR-010): this
            // catch is now the SOLE fresh-login suspension vector — the mount
            // stored-key probe + its adopt/5d branches were deleted, so the
            // 403 always lands here. Parse the 403 dict so the appeal CTA
            // renders instead of the generic teams error card.
            try {
              const b = await teamsRes.json()
              teamsSuspendDetail = suspendedFromDetail(b && b.detail)
            } catch {
              // non-JSON 403 body — fall through to the fail-closed generic
            }
          }
          if (teamsRes.ok && Array.isArray(teamsList)) {
            // Round-12: a sign-out during this fetch must not resurrect teams
            if (sessionTokenRef.current === SESSION_PRESENT) setTeams(teamsList)
          } else {
            // #1566 (review P1): a 200 with a non-array body is NOT 'no
            // teams' — it must fail CLOSED, never flip an existing user
            // into a surprise provisioning/key rotation.
            // #1566 (code-review P1): a transient API failure is NOT 'no
            // teams' — fail CLOSED to the error card rather than flipping an
            // existing user into a surprise provisioning (key rotation).
            if (teamsSuspendDetail) {
              // #2167 round-3 (P3): the adjacent 200 branch re-checks the
              // session token (Round-12) — a SIGNED_OUT racing the 403 must
              // not land the blocking suspension card on an ended-session
              // tab; fall through to the tail's end-session handling instead.
              if (sessionTokenRef.current !== SESSION_PRESENT) {
                setAuthed(false)
                setMountError('Your session ended — sign in again.')
                setChecking(false)
                return
              }
              setAuthed(false)
              setMountError(teamsSuspendDetail.message || 'Organization suspended')
              setSuspended(teamsSuspendDetail)
              setChecking(false)
              return
            }
            throw new Error('Could not load your organizations — try again.')
          }
        } catch (e) {
          // #1566 (review P2): fail CLOSED for any non-array/empty result —
          // the throw's premise is 'not a valid teams array'.
          if (!Array.isArray(teamsList) || !teamsList.length) {
            setAuthed(false)
            setMountError((e && e.message) || 'Could not load your organizations — try again.')
            setChecking(false)
            return
          }
        }

        // A map opened from setup may return via sign-in. Never substitute
        // a different organization's map when access has changed.
        const mapOrg = initialMapRoute?.orgId
        const mapTeam = mapOrg && teamsList.find((t) => t.org_id === mapOrg && !t.suspended_at)
        if (mapOrg && !mapTeam) {
          throw new Error('This account doesn’t have access to that organization’s map.')
        }
        const oauthOrg = hostedOAuthReturnCtxRef.current?.orgId
        const oauthTeam = oauthOrg && teamsList.find((t) => t.org_id === oauthOrg && !t.suspended_at)

        // #2323 (Option B): a first-timer (valid session, NO teams) is NOT
        // provisioned at mount — a display-name phantom org would exist
        // before the user names anything (the two-org confusion this fix
        // removes). The wizard's org-create step IS the provisioning door:
        // its submit calls tenant-provision with the typed name (deterministic
        // org_id), and the welcome key + demo seed land on that one org.
        if (!teamsList.length) {
          if (sessionTokenRef.current === SESSION_PRESENT) {
            // The welcome card must render: leave the checking state + mark
            // authed (the normal completeLogin path never runs for first-timers).
            // #3501: `sessionRef` holds the BFF profile (no access token — for
            // the BFF session the browser has none); the first-org
            // provisioning call reads its own session server-side.
            sessionRef.current = { user: profile, expiresAt: gate.expiresAt }
            setChecking(false)
            setAuthed(true)
            setWelcomeMode(true)
            setWelcomeProvisioning(false)
            // #1660: prefill the archived seed step's Subject from the OAuth
            // identity now (no team exists to read); the Project resolves
            // once the org is created.
            setWizardSubject(profile.displayName
              || (profile.email ? profile.email.split('@')[0] : '') || 'me')
          }
          return
        }

        // #2246 (ADR-010): session-only landing. The #2167 stored-key probe
        // (the last key-authed browser fetch — the "rule-1 exemption") and its
        // adopt/drop/keep-suspended machinery are DELETED: a session-authed
        // browser never holds or acts on an API key. The KEY_STORAGE residue
        // was already purged at session resolution above; this tail only pins
        // the team and completes the session-only login — every overview read
        // rides the session JWT (#1828/#2167), and keys are MANAGED (create /
        // rotate / revoke / toggle from the API Keys table) but never held.
        // #1912: pin the first HEALTHY team BEFORE completeLogin so its team
        // reads go out pinned (q = '?org_id=...') — without the pin a
        // multi-membership user whose FIRST membership is suspended would 403
        // into the error card on every reload (the old 5b-adopt also pinned).
        // An ALL-suspended session 403s the /v1/organizations fetch itself and renders
        // the appeal card there (round-2 reviewer F1) — the teams-fetch catch
        // above is that mechanism; no probe belt is needed.
        if (!orgIdRef.current && teamsList.length) {
          const firstHealthy = mapTeam || oauthTeam || teamsList.find((t) => !t.suspended_at) || teamsList[0]
          if (firstHealthy) {
            setCurrentOrgId(firstHealthy.org_id)
            orgIdRef.current = firstHealthy.org_id
          }
        }
        // Round-9: a SIGNED_OUT during the mount must not complete the login
        // on the tab the user just signed out of.
        if (!sessionTokenRef.current) { setAuthed(false); setChecking(false); setMountError('Your session ended — sign in again.'); return }
        // completeLogin('') renders session-only — zero key state, zero slot
        // writes (the apiKey state was cleared at session resolution; a
        // falsy value must never land in localStorage, #1830/#2167).
        setAuthMode('session')
        await completeLogin('')
      } catch (e) {
        // #1559/#1567 (review P0): never leave the user on the silent
        // redirect shell — authed was set EARLY, so an escaped throw (e.g.
        // localStorage blocked in private mode during the mount / team load)
        // would otherwise leave mountError set-but-unrendered (the card is
        // !authed-gated). Flip authed so the card + Retry render.
        setMountError((e && e.message) || 'Something went wrong loading the dashboard — try again.')
        setAuthed(false)
        setChecking(false)
      }
    })()
  }, [])

  // #3501/#4054: replaced the supabase `onAuthStateChange` subscription. For the
  // BFF session the browser holds no client session to observe — there is none —
  // so the only remaining signal that the session may have changed underneath this
  // tab (a sign-out in another tab, an expired/revoked session) is window
  // focus. Re-read `/api/session` then, and mirror the outcome:
  //   signed-in      → start fresh only if the account changed in another tab
  //   signed-out 401 → clear this account, confirm any overlapping sign-in
  //   unavailable 503 → DO NOTHING. A store fault must never sign the user out
  //                     (#3485) — the next focus/action retries.
  React.useEffect(() => {
    let nextRead = 0
    let latestConfirmed = 0
    let disposed = false
    const onFocus = async () => {
      if (!sessionTokenRef.current) return  // nothing established to re-validate
      const read = ++nextRead
      const outcome = await readSession()
      if (disposed || read < latestConfirmed || !sessionTokenRef.current) return
      const action = sessionGateAction(outcome)
      // A later unavailable check says nothing about who is signed in. Only
      // a confirmed identity or sign-out supersedes an earlier focus check.
      if (action === 'error') return
      latestConfirmed = read
      const mountedId = sessionMetaRef.current?.id
      const changedAccount = action === 'render' && mountedId && outcome.user.id !== mountedId
      // An older 401 can arrive during a new sign-in. Discard the old
      // account now, then let the initial session check decide whether to
      // redirect, keeping the current address if the new login succeeded.
      const recheckSignOut = action === 'bounce' && read < nextRead
      if (changedAccount || recheckSignOut) {
        sessionTokenRef.current = null
        // An account change remounts the dashboard. The setup overlay owns
        // #/setup, so leave it for the tab the user opened setup from before
        // remounting — otherwise the fresh mount would reopen the old
        // account's setup overlay over the new account (#17117).
        if (window.location.hash === SETUP_HASH) {
          const ret = (window.history.state && typeof window.history.state.returnHash === 'string'
            && window.history.state.returnHash) || '#/keys'
          window.history.replaceState({}, '', ret)
        }
        onAccountChange()
        return
      }
      if (action !== 'bounce') return
      // A 401 confirmed signed-out: mirror logout()'s local teardown and leave.
      sessionTokenRef.current = null
      setTeams([])
      setAuthed(false)
      savePendingMapHash(window.location.hash)
      bounceToAuth()
    }
    window.addEventListener('focus', onFocus)
    return () => {
      disposed = true
      window.removeEventListener('focus', onFocus)
    }
  }, [onAccountChange])

  async function refreshTeam(key, expectedOrgId, seq) {
    // P1 (code-review): extracted team refetch — the success-return poll loop
    // used an undefined `jl` (dead code); this is the real refetch.
    // P2 (code-review): key param so the refetch targets the selected team —
    // the overview cards + header tier badge read /v1/team, which resolves
    // the team from the session + pinned ?org_id=.
    // #2246 (ADR-010): the read rides the SESSION JWT (dual-auth
    // get_current_org_session) + pinned ?org_id= so multi-membership users
    // resolve the SELECTED team, not the first membership. The key param is
    // unused in session mode — the key-only fallback callers (stored-key
    // reuse / switchTeam with a fresh mint) were deleted with the held key;
    // all call sites pass '' (kept for signature stability).
    const _teamAtCall = expectedOrgId || orgIdRef.current
    const q = _teamAtCall ? `?org_id=${encodeURIComponent(_teamAtCall)}` : ''
    const t = await api(`/v1/team${q}`, { useSession: true })
    // Round-13/14 (P2): never land a team's data under a different team's
    // selection. Two guards:
    //  - expectedOrgId (checkout poll pin): null on Stripe-return loads
    //    (poll effect runs before bootstrap sets orgIdRef), so also...
    //  - response-identity: t.org_id vs orgIdRef.current — catches the
    //    null-pin case AND a stale closure key (poll captured team A's key,
    //    user switched to B → /v1/team with A's key returns A's data).
    if (expectedOrgId != null && orgIdRef.current !== expectedOrgId) return t
    if (t?.org_id && orgIdRef.current && t.org_id !== orgIdRef.current) return t
    // #1906 (code-review P2): optional monotonic seq — welcome-path callers
    // that must win over concurrent refreshes (the post-seed refire) tag
    // their call; a response tagged with a stale seq is dropped so a
    // pre-seed point_count can never clobber the post-seed count.
    if (seq != null && seq !== teamRefreshSeqRef.current) return t
    setTeam(t)
    return t
  }

  async function loadAlerts(tid) {
    // #308 (R7): session-authed alert history — reachable even while the
    // team is suspended (API-key routes 403 by design).
    // ⛔ A terminal decline: nothing re-runs `loadAlerts`, so a bell left on
    // "never read" would be the all-clear lie forever (#14694 review P2). Raising
    // `alertsUnstarted` is what lets the CLOSED bell say so — and raising it HERE,
    // rather than inferring it from "not loaded yet", is what keeps the bootstrap
    // window silent. The stale-Organization guard BELOW deliberately does not raise
    // it: that read is replaced by a newer one.
    if (!sessionTokenRef.current || !tid) { setAlertsUnstarted(true); return }
    // Captured BEFORE the first await — this is what makes the guard below a
    // question about THIS read rather than about the current selection.
    const orgAtCall = orgIdRef.current
    // …and the read must BE for the Organization that is current when it starts.
    // The in-flight guard compares the ref before and after the awaits, so it
    // cannot see a caller that captured `tid` BEFORE an await of its own and then
    // handed us the stale value: `acknowledgeAlert` does exactly that (it holds
    // `tid` across the acknowledgement POST at `main.jsx` acknowledgeAlert). If a
    // switch lands during that POST, `orgAtCall` is the NEW Organization while
    // `tid` is the OLD one — the guard then compares B to B, passes, and writes
    // the OLD Organization's episodes under the NEW one's header, with the ledger
    // key already switched, so a snooze taken there lands in the wrong key — and
    // the card was written when `snoozedUntil` had no incident gate; it has one
    // now (`effectiveSnoozedUntil`), which bounds the damage but does not make a
    // stale read safe. The same stale read also
    // stamps `alertsUnavailable` on the new Organization in its failure arm.
    // A not-yet-known Organization (the first-organization read, `orgAtCall`
    // null) is still allowed — that is a real read for the org being selected.
    if (orgAtCall && orgAtCall !== tid) return
    // ⛔ STALE means "the Organization changed under this read AND this read was
    // not for the Organization that is current NOW". Both halves are needed, and
    // the second is #14694's P2: the pre-request guard above lets a
    // first-Organization read through (`orgAtCall` null is a real read), and
    // `completeLogin` starts exactly that read and THEN pins the first selectable
    // org — so `orgIdRef.current` moves null -> X while `tid` is already `X`. A
    // capture-only guard compares `X !== null`, discards a read that was FOR the
    // current Organization, and this path resets neither flag — leaving
    // `alertsRequested` true and `alertsLoaded` false forever, i.e. the panel
    // renders "Checking for notifications…" for the rest of the session over a
    // feed nothing ever re-reads (`loadAlerts` is not in the `[currentOrgId]`
    // effect and is not polled). Accepting the response when `tid` IS the live
    // org still discards a real switch (A -> B keeps `B !== tid`) and a logout
    // (keeps `null !== tid`), so nothing the capture guard protects is lost.
    const stale = () => orgIdRef.current !== orgAtCall && orgIdRef.current !== tid
    // Every guard that can abandon this call runs ABOVE this line, so setting it
    // here means exactly "a request is starting now" — a discarded call leaves
    // the feed honestly unrequested rather than claiming a check that never began
    // (#14694 F5).
    setAlertsRequested(true)
    setAlertsUnstarted(false)
    try {
      // #3501: same-origin proxy; the `__Host-session` cookie authenticates.
      const res = await fetch(`${API_BASE}/v1/team/alerts?org_id=${encodeURIComponent(tid)}`)
      if (res.ok) {
        // #10156: the three facts the feed can carry — rows, `scan_saturated`
        // (the server's scan was CUT, so an empty feed may still hide alerts;
        // round-8 review finding) and `unavailable` (the read itself failed, so
        // "no alerts" would be an all-clear we cannot back; round-23 finding).
        // Parsed by `feedStateOf`, which is where they are TESTED — this
        // component has no unit coverage, so logic kept here is logic that can
        // regress silently (a mutant that dropped `unavailable` survived the
        // whole dashboard suite).
        const feed = feedStateOf(await res.json())
        // #14686: an Organization switch can invalidate this read while it is in
        // flight. The bell is ALWAYS MOUNTED in the header, so writing a previous
        // org's feed here would list its rows — and let a snooze/dismissal
        // written against them land in the NEW org's key. Same guard discipline
        // as the members/graphs loaders.
        //
        // ⛔ CAPTURE-AND-COMPARE, the same `_teamAtCall` idiom loadAll, loadRepos
        // and loadBranches already use — NOT a comparison of the live ref against
        // `tid`. (`loadGraphs` deliberately compares the live ref against its own
        // `orgId` PARAMETER instead; that is correct there and only there, because
        // its callers always pass the current org. `loadAlerts`' wizard caller
        // does not, which is exactly why it must capture.) Two earlier forms were both wrong, and
        // this replaces both:
        //
        //  * `orgIdRef.current !== tid` wrongly DISCARDS a legitimate read when
        //    no Organization is current yet. That is reachable: the org-creation
        //    wizard calls `loadAlerts(t.org_id)` after `await loadTeams()`, and
        //    `loadTeams` only pins when it actually got a selectable row — so on
        //    a failed/empty `/v1/organizations` a first-timer's read is dropped,
        //    with no recovery (`loadAlerts` is not in the `[currentOrgId]` effect
        //    and is not polled).
        //  * `orgIdRef.current && orgIdRef.current !== tid` fixes that by also
        //    ALLOWING the null case — which lets a response that lands AFTER a
        //    logout (`orgIdRef.current = null`) write into the next state.
        //
        // Capturing the org at call time and comparing after the awaits gets both
        // right: the guard means "did the Organization change under this read,
        // and is this read not for the one that is current now?" — so a switch
        // (A -> B) discards, a first-org read (null -> null) is allowed, and a
        // first-org read that lands after the org was pinned to ITS OWN target is
        // allowed too (`stale()`'s second half).
        //
        // ⛔ Logout is `A -> null` when the read was for a KNOWN Organization: that
        // discards. It does NOT discard the FIRST-Organization read, and this
        // comment used to claim it did — with `orgAtCall` null, logout leaves
        // `orgIdRef.current = null`, so `null !== null` is false and the response
        // is ACCEPTED after logout. Harmless in practice (logout navigates away
        // through `bounceToAuth()`), but the guard's stated contract was wrong
        // about the one window that is also `completeLogin`'s common path — state
        // the real behaviour rather than a rule the code does not implement.
        if (stale()) return
        setAlerts(feed.alerts)
        setAlertsSaturated(feed.saturated)
        setAlertsUnavailable(feed.unavailable)
        setAlertsLoaded(true)
      } else {
        // A non-2xx is a FAILED read, not an empty feed. The SAME staleness guard
        // applies here as on the success branch: stamping A's failed read onto B's
        // state makes B's closed bell say "the alerts could not be loaded" about a
        // read B never made — a claim about the wrong Organization (review finding).
        // Same guard as the success branch.
        if (stale()) return
        setAlertsUnavailable(true)
        setAlertsLoaded(true)
      }
    } catch {
      // Best-effort — alert history never blocks the dashboard — but the panel
      // must be able to say it could not look. Guarded for the same reason as the
      // arms above: the read may have started before an Organization switch.
      if (stale()) return
      setAlertsUnavailable(true)
      setAlertsLoaded(true)
    }
  }

  async function acknowledgeAlert(alert) {
    // #10156: the acknowledgement is persisted SERVER-side (an abuse_events
    // row keyed by the episode), never in a cookie or this component's state —
    // a dismissal that evaporates on the next device, reload or deploy is not
    // a dismissal. So the local list is only updated from a CONFIRMED write:
    // the row is re-fetched, not optimistically hidden, because hiding a row
    // the server did not record would re-show it on the next poll and read as
    // a broken control.
    const tid = orgIdRef.current
    if (!tid || !alert || !alert.episode) return
    setAckError(null)
    setAckPending(alert.episode)
    try {
      const res = await fetch(`${API_BASE}/v1/team/alerts/ack`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        // `rendered_at` is what this render actually showed, sent as an
        // ASSERTION (the server derives the window itself). If the episode has
        // moved past it on the incident register, the server refuses with 409
        // instead of writing a dismissal that would also cover the newer row —
        // e.g. a second suspension that arrived after the render.
        body: JSON.stringify({
          org_id: tid,
          episode: alert.episode,
          rendered_at: alert.at || undefined,
        }),
      })
      if (!res.ok) {
        // A REFUSAL is not a transient failure, and telling the reader to "try
        // again" on one is the same unactionable-remedy defect this change
        // exists to remove (review nit). The statuses below are the ones the
        // route actually returns: 403 (role), 404 (episode no longer in our
        // feed), 409 (the episode moved on since this render), 422 (missing
        // org_id/episode), 503 (store failure — that one IS retryable).
        // The 409 is deliberately NOT a retry: what the reader saw is no longer
        // current, so the honest next step is to look at what is.
        const refusal = {
          403: 'Only an owner or admin can acknowledge an alert.',
          404: 'That alert is no longer in the feed — reload to refresh.',
          409: 'This alert changed since it was shown — reload to see what is current.',
          422: 'That alert could not be identified — reload to refresh.',
        }[res.status]
        setAckError({
          episode: alert.episode,
          // #14686 (review finding, P3): the ledger branch now STATES this
          // refusal, and it has no row to attach it to — so it must carry the
          // Organization it belongs to and the alert it is about. `switchTeam`
          // clears it, but a refusal still IN FLIGHT when the switch lands would
          // otherwise announce org A's sentence inside org B's panel, and say
          // "that alert" above a list of many.
          orgId: tid,
          label: alert.label || '',
          message: refusal
            || 'Could not save that acknowledgement — try again.',
        })
        if (refusal) await loadAlerts(tid)
        return
      }
      await loadAlerts(tid)
    } catch {
      setAckError({
        episode: alert.episode,
        orgId: tid,
        label: alert.label || '',
        message: 'Could not save that acknowledgement — try again.',
      })
    } finally {
      setAckPending(null)
    }
  }

  async function completeLogin(key) {
    setError('')
    const teamAtCompleteLogin = orgIdRef.current
    // #1841: fire the overview card loads in PARALLEL with the /v1/team
    // gate — the old code awaited /v1/team FIRST (waterfall: team → keys/
    // sessions/teams/backups → members/graphs via the currentOrgId
    // effect), so every card sat blank during the team round-trip. Each
    // loader carries its own orgIdRef staleness guard, so racing them
    // against the team fetch is safe; /v1/team still owns setTeam +
    // setAuthed (the section gate) below. (loadGraphs/loadMembers ride
    // the currentOrgId effect, fired by the mount pin of the session-only
    // landing — #1912 first-healthy pin before completeLogin('') — and by
    // switchTeam.)
    const cardLoads = Promise.all([
      loadAll(key),
      loadTeams(),
      loadBackups(key),
    ]).catch(() => {})
    try {
      // #1828 (review) / #2246 (ADR-010): session-driven Team card — the
      // session-only landing's #1912 first-healthy pin fed completeLogin(''),
      // so the read goes out pinned ?org_id=<selected> and resolves the
      // SELECTED team, not the first membership (multi-membership users).
      // api() useSession is the only auth leg — no key fallback exists in
      // session mode (the held-key/stored-key callers are deleted).
      const q = teamAtCompleteLogin ? `?org_id=${encodeURIComponent(teamAtCompleteLogin)}` : ''
      const t = await api(`/v1/team${q}`, { useSession: true })
      // #1567 (review P1): the chrome renders early, so a team switch can
      // land DURING this await — never land team A's data under team B's
      // selection (the refreshTeam response-identity guard, applied here).
      // The in-flight cardLoads land only where their own staleness guards
      // allow (the switch's loaders own the data under the new selection).
      if (t?.org_id && orgIdRef.current && t.org_id !== orgIdRef.current) return
      setTeam(t)
      setAuthed(true)
      loadAlerts(t?.org_id)  // fire-and-forget (#308 R7)
      await cardLoads
    } catch (e) {
      // #1856 P0: bail on staleness FIRST — a mid-flight team switch means
      // this catch belongs to the PREVIOUS team's request, and the switch's
      // own flow owns error state under the new selection. Running
      // setAuthed(false) before the bail left the user on the dead
      // "Redirecting to the sign-in page…" shell (mountError never set,
      // authed false, no navigation). The finally below still runs on the
      // return, so the busy/checking cleanup is preserved. Bails before
      // setSuspended too — a stale team's suspension must not stick to the
      // switched session.
      if (teamAtCompleteLogin !== null && orgIdRef.current !== teamAtCompleteLogin) return
      if (e && e.suspended) setSuspended(e.suspended)  // #308
      setError(e.message === 'Invalid API key' ? 'Invalid API key — check your key and try again.' : e.message)
      setAuthed(false)
      // #1559 (review P2): a /v1/team or load 5xx during the session-only
      // mount must NOT leave the silent redirect shell — same class as the
      // mount/load failure. The error card (mountError) is the only
      // renderable state.
      // #1719 (Task 6): 5xx → the honest unavailable copy (never a raw
      // "Internal server error" string).
      // #1842 P2-4: the #1830 null-key path captures teamAtCompleteLogin ===
      // null — loadTeams' Round-8 fallback can pin orgIdRef while /v1/team
      // is in flight, and the old `!==` guard then saw list[0] !== null and
      // bailed silently (stranded on the redirect shell). Only a REAL
      // mid-load switch (a non-null capture that moved) bails now.
      const errStatus = (e && e.status) || 0
      setMountError(errStatus >= 500
        ? UNAVAILABLE_COPY
        : (e && /429|rate limit/i.test(e.message))
          ? 'Too many requests from this network — try again in a minute.'
          : (e && e.message) || 'Could not load your dashboard — try again.')
    } finally {
      setBusy(false)
      setChecking(false)
    }
  }

  // #3501/#4054 (dead-code removal): the client-side login/signup card
  // (`authProvider`, `authEmailPassword`, and the `authIsSignup`/`authEmail`/
  // `authPassword`/`authBusy` state) was UNREACHABLE — #1511 removed the
  // login/key card and the only !authed surface is the claim-paste screen.
  // Both functions called the supabase client's OAuth / password sign-in
  // helpers, which cannot work under the BFF (for that session the browser
  // holds no client session), so the dead token-holding path is deleted rather
  // than left in place. Sign-in lives on the /auth surface; the dashboard
  // redirects there.

  // #1511: the key-paste `login()` handler was deleted — the dashboard never
  // shows a login/key-only screen (the claim-paste screen handles anon keys).
  // #1082 (PR1): claim-card handlers — attach a provider-verified identity
  // to an anon team (same key, same graph, memories intact).
  async function claimSignIn(provider) {
    setClaimError('')
    // #1511 (code-review P2): the claim uses the VISIBLE input (apiKey
    // state mirrored into the ref) — what's on screen is what's used.
    // #2246 (ADR-010): the apiKey initializer is zeroed and the legacy
    // KEY_STORAGE slot is purged on session mounts, so the paste box starts
    // EMPTY and holds exactly what the user pasted — no pre-filled stored
    // key antecedent. A wrong-team key 403s with the claim error. No hidden
    // localStorage fallback.
    const k = (apiKeyRef.current || '').trim()
    if (!k.startsWith('tt_')) {
      setClaimError('Paste your tt_ API key above, then connect a login to claim your organization.')
      return
    }
    // Key survives the OAuth redirect via sessionStorage (same-tab PKCE
    // round-trip). NEVER in redirectTo — GoTrue puts it in the OAuth state
    // URL → leak. Raw key = sessionStorage only (P1-2). The non-secret
    // tt_claim_pending marker (cross-origin intent for welcome/signin/
    // signup routing) is set alongside — it carries NO credential.
    try { sessionStorage.setItem(CLAIM_KEY_STORAGE, k) } catch { /* best-effort */ }
    setClaimPendingMarker()
    try { window.setLastAuthMethod(provider); setLastAuthMethod(provider) } catch { /* best-effort */ }
    setClaimBusy(true)
    try {
      // #4054: the BFF starts the provider flow (`GET /auth/start`) and returns
      // the browser to `?claim=1` via the persisted, re-validated `next`. A
      // same-tab redirect keeps sessionStorage (the raw key) alive — a popup
      // would lose it (pinned in e2e). Navigate, never fetch: the response is a
      // cross-origin redirect.
      const claimNext = `${window.location.pathname}?claim=1`
      window.location.assign(`/auth/start?provider=${encodeURIComponent(provider)}&next=${encodeURIComponent(claimNext)}`)
    } catch (err) {
      setClaimError((err && err.message) || 'Sign-in failed — try again.')
      setClaimBusy(false)
    }
  }

  async function claimEmailPassword() {
    // #1148-ux review: third identity option — attach email+password. The
    // server creates the Supabase auth user (admin API, #801 path) and links
    // the anonymous membership to it (claim_membership RPC) — same key, same
    // graph. Session key comes from the ref (already authed).
    setClaimError('')
    const k = (apiKeyRef.current || '').trim()  // #1511: pasted key required
    if (!k.startsWith('tt_') || !claimEmail.includes('@') || claimPassword.length < 6) {
      setClaimError('Enter a valid email and a password of at least 6 characters.')
      return
    }
    setClaimBusy(true)
    try {
      const res = await fetch(`${API_BASE}/v1/claim/email`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ api_key: k, email: claimEmail.trim(), password: claimPassword }),
      })
      if (res.ok) {
        // #1511 (code-review r2, P3 hygiene): a successful email claim must
        // clear the claim markers — a stale tt_claim_pending would hijack
        // the next /auth visit's redirect to the claim route.
        try { sessionStorage.removeItem(CLAIM_KEY_STORAGE) } catch { /* best-effort */ }
        clearClaimPendingMarker()
        setClaimKey('')
        // #1148 review P2: sign in with the just-created credentials so the
        // user lands in SESSION mode (not stuck on the claimed-team gate).
        // #4054: server-side password grant (`POST /auth/password`) — it mints
        // the `__Host-session` cookie. A failure (including a 401 credential
        // rejection) is NOT a sign-out and never redirects; we still reload so
        // the completed claim is reflected and the user can sign in from the
        // auth card.
        try {
          await authAction('/auth/password', { email: claimEmail.trim(), password: claimPassword })
          try { window.setLastAuthMethod('email'); setLastAuthMethod('email') } catch { /* best-effort */ }
        } catch { /* fall through to reload */ }
        // If sign-in failed for any reason, reload — the claim is done, the
        // user can log in from the auth card.
        window.location.reload()
        return
      }
      let msg = `Couldn't connect (HTTP ${res.status}).`
      try {
        const b = await res.json()
        msg = apiErrorText(res.status, b) || msg
      } catch { /* non-JSON body */ }
      setClaimError(msg)
    } catch (e) {
      setClaimError((e && e.message) || `Couldn't connect — try again.`)
    } finally {
      setClaimBusy(false)
    }
  }

  async function performClaim(key) {
    // POST /v1/claim — both credentials in ONE request: the session (the
    // HttpOnly `__Host-session` cookie, attached to the same-origin proxy
    // request) and the pasted tt_ key (body). #3501: NO token argument and no
    // Authorization header — for the BFF session the browser holds neither.
    const res = await fetch(`${API_BASE}/v1/claim`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ api_key: key }),
    })
    return res
  }

  async function logout() {
    setAccountMenuOpen(false) // #1148-ux: close the blob dropdown on logout

    // #3501/#4104: sign-out is a SERVER operation now — the GoTrue session lives
    // behind the BFF, so only POST /api/session (which revokes the D1 handle
    // and clears the HttpOnly cookie) can end it. The supabase client's
    // sign-out is gone: for the BFF session the browser holds no client session
    // for it to clear, and clearing only the legacy cookie would leave the user
    // signed in on reload.
    //
    // CHECK THE RESPONSE, and tear nothing down until it succeeds. `/api/session`
    // answers 503 WITHOUT clearing the cookie when the D1 revoke did not land
    // ("never report a successful sign-out on a failed write"). A 503 RESOLVES
    // NORMALLY — the old `try/catch` only covered transport faults — so the code
    // navigated to /auth anyway, whose head probe GETs /api/session, sees the
    // still-live session (200), and bounces the user straight back. Sign-out
    // then appeared to work while the handle stayed usable for its full TTL. On
    // failure: surface it, keep the user signed in visually, and DO NOT navigate.
    let revoked = false
    try {
      // #4104 (cycle 2): the BFF's shared CSRF guard now covers this route, and
      // its media-type layer requires `application/json` (a form cannot send
      // it). Send it explicitly — otherwise the real sign-out 415s. The body is
      // empty: the guard checks the header, not a payload.
      const res = await fetch(`${API_BASE}/session`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin',
      })
      revoked = !!res && res.ok
    } catch {
      revoked = false
    }
    if (!revoked) {
      setError('Could not sign out \u2014 please try again.')
      return
    }

    localStorage.removeItem(KEY_STORAGE)
    setApiKey('')
    apiKeyRef.current = null
    setAuthed(false)
    setTeam(null)
    setStaleFired(false) // #1858: null→null when logging out from the terminal '—' state — the reset effect won't fire, so clear the per-load latch directly; the next session's skeleton must get a fresh floor
    setKeys([])
    setKeysLoaded(false)
    // #3783 (review P2): the failed/stalled read's state is per-user — never
    // let one session's keys-read error (or a fired wait bound) land on the next.
    // The helper also RE-ARMS the bound: logout leaves `keysLoaded` false, so
    // clearing the flags alone would let the next session's read hang unbounded.
    resetKeysLoadUnresolved()
    setSessions([])
    setNewKey(null)
    setPublicApiKeysByOrg({}) // #17112: one-time public-API keys are per-session
    setNewKeyExpiresAt(null) // #2426: expiry echo rides the show-once card
    // #4330 (review cycle 2, P2): the dialog's cap notice is per-session data.
    setKeyModalCapNotice('')
    // #17585: clear export, re-auth, permission-graph, and matrix modal state on logout.
    exportReqRef.current += 1
    setExportDialog({
      open: false,
      orgId: '',
      orgName: '',
      graphId: null,
      graphName: '',
      format: 'tortoise',
      liveOnly: false,
      excludeEpisodic: false,
      busy: false,
      error: '',
      notice: '',
    })
    setPermGraphId('')
    setReauthOpen(false)
    setReauthReason('')
    pendingReauthRef.current = null
    reauthRetriedRef.current = false
    setNewKeyMatrix({
      mode: 'all',
      allCaps: { ...emptyCaps(), read: true, write: true, delete: true },
      graphs: {},
      spaces: {},
    })
    // #4429: the rotate outcomes belong to the old user. (A team switch
    // deliberately does NOT clear them — see `switchTeam`.)
    setRotateOutcomes({})
    // #1082: clear the claim intent on logout (a stale pasted key must not
    // auto-claim the next user's session).
    setClaimKey('')
    setClaimError('')
    try { sessionStorage.removeItem(CLAIM_KEY_STORAGE) } catch { /* best-effort */ }
    clearClaimPendingMarker()
    // #2002 (W6): no cross-user transcript/delete-state bleed on logout
    clearSessionDetail()
    setSessionDeletingId(null)
    setSessionsActionError(null)
    // #2195 (durable connect key): drop the wizard's minted/pasted durable key
    // on logout — plaintext key state must never survive to the next session.
    setWizardDurableKey('')
    setWizardDurablePaste('')
    setWizardDurableError('')
    // #3428/#2937 (lane B3, review cycle 7 item 4): logout is the one connect
    // exit that missed the mint-402 cap flag; a fresh session must not inherit
    // it (the flag is session/team-scoped, like the key state beside it).
    setWizardDurableCapped(false)
    setWizardShowPaste(false)
    // #2246 (review, P1): hygiene — the shown-once welcome plaintext is
    // session-scoped; drop it with the other key state on logout.
    setWelcomeKey('')
    // #2323 (code-review): the first-run provisioning labels are session-
    // scoped too — a logout must not leak the previous session's org name
    // into the next login's welcome header/step-1 summary.
    setWelcomeOrgName('')
    setWelcomeGraphName('')
    setWelcomeTeamReady(false)
    // C7 #2116 (R1): the one-time reveal is session-scoped — a logout must
    // never leave plaintext mounted for the next login.
    setRevealKey(null)
    setGraphs([])
    setGraphsLoaded(false) // Round-27: symmetry with switchTeam
    setMembers(null)
    setMembersStatus('loading')
    setCurrentOrgId(null)
    setTeams([])                       // Round-4: drop the previous session's teams
    // #1893 (code-review P2): a fresh login is a NEW team session — reset
    // the hydration latch + persist gate + scope state so the next session
    // re-hydrates from the server (a change made on another device must be
    // picked up; the stale in-memory scope must never overwrite the server
    // value on the first toggle).
    hydratedOrgIdRef.current = null
    scopeReadyRef.current = false
    scopeTouchedRef.current = { issues: false, docs: false }
    issuesScopeRef.current = { repos: [] }
    docsScopeRef.current = { repos: [], branches: {} }
    issuesPersistedJsonRef.current = '[]'
    docsPersistedJsonRef.current = '[]'
    issueAnalysisRef.current = ISSUE_ANALYSIS_DEFAULT_SETTINGS
    issueAnalysisChoiceRef.current = ISSUE_ANALYSIS_WINDOW_CHOICES.DAYS_90
    issueAnalysisPersistedJsonRef.current = ISSUE_ANALYSIS_DEFAULT_WIRE_JSON
    issueAnalysisRequestedJsonRef.current = ISSUE_ANALYSIS_DEFAULT_WIRE_JSON
    issueAnalysisTouchedRef.current = false
    issueAnalysisDirtyFieldsRef.current = {}
    analysisReadyRef.current = false
    hydratedAnalysisOrgIdRef.current = null
    setIssueAnalysis(ISSUE_ANALYSIS_DEFAULT_SETTINGS)
    setIssueAnalysisChoice(ISSUE_ANALYSIS_WINDOW_CHOICES.DAYS_90)
    setMemoryErrors((e) => (e.analysis ? { ...e, analysis: '' } : e))
    onboardingStaleRef.current = false  // #1893 (review P3): a failed-switch stale flag must not leak across logout
    setOnboardingOrgId('')
    setReposLoadFailed(false)
    setReposLoaded(false)
    setReposList([])
    setBranchLists({})  // #1893 (review P2): don't carry the previous session's cached branches
    setDocsScope({ repos: [], branches: {} })
    setIssuesScope({ repos: [] })
    sessionTokenRef.current = null      // Round-4: never reuse the previous user's JWT
    setError('')                        // Round-4: stale error banner must not survive
    setBackupInfo(null)                 // Round-5: no cross-session backup data leak
    setBackupsStatus('loading')         // #1923: mirror the backupInfo reset
    orgIdRef.current = null            // Round-5: hygiene (inert, but consistent)
    setCheckoutPending(false)           // Round-6: no stuck 'Opening checkout…' for the next user
    setInviteEmail('')                  // Round-9: no half-typed invite from the previous user
    setInviteRole('member')
    setNewGraphName('')

    // #1511: the key-only card is gone — after signOut the dashboard has NO
    // !authed UI. Always go to /auth (origin-aware; the app-origin gate emits
    // the absolute target) so the sign-out lands on the login page instead of
    // the dead redirect shell. Sign-out is the server `POST /api/session`
    // (the fetch above), which clears the HttpOnly `__Host-session` cookie;
    // there is nothing client-side to clear — for the BFF session the browser
    // holds no session.
    bounceToAuth()
  }

  async function loadAll(key) {
    const _teamAtCall = orgIdRef.current // Round-10: staleness guard — a rapid
                                          // A→B→C switch must not land B's data
                                          // under team C's header
    // #1828: overview reads ride the SESSION JWT (get_current_org_session
    // dual-auth) instead of the freshly-minted bootstrap key — the Team /
    // Keys / Sessions cards render without a key mint, and the review-P1
    // ungated reads keep tt_ keys working on flag-off teams, so the
    // 3-active bootstrap cap + max_api_keys deadlock no longer blocks the
    // overview itself (the mint still matters for agent keys + management
    // writes). Multi-team: pin ?org_id= so the cards track the team
    // switcher (session resolution defaults to the first membership).
    // #2246 (ADR-010): the key param is unused in session mode — all call
    // sites pass '' (kept for signature stability only).
    const q = _teamAtCall ? `?org_id=${encodeURIComponent(_teamAtCall)}` : ''
    try {
      const [k, s] = await Promise.all([
        api(`/v1/team/keys${q}`, { useSession: true }),
        api(`/v1/sessions${q}`, { useSession: true }),
      ])
      if (orgIdRef.current !== _teamAtCall) return // stale switch response — don't land B's keys under C
      setKeys(Array.isArray(k) ? k : k.keys || [])
      setKeysLoaded(true)
      setKeysLoadError('')
      // #2246 (ADR-010): the rule-5/7 held-key classification hook is DELETED
      // — no held key exists to classify in session mode (apiKey state is ''
      // and the KEY_STORAGE slot was purged at session resolution). keys[]
      // stays UNFILTERED in state (bootstrap/expiring rows included) so
      // managedKeys (isManagedKey render filter) + durableConnectKey's
      // rows-resolution keep working off the full payload.
      setSessions(Array.isArray(s) ? s : s.sessions || [])
      setSessionsLoaded(true)
      // #4355: return the loaded rows so a caller that must decide something
      // from the TRUE state (the rotate catch's ambiguous-failure branch) reads
      // the same payload this call landed in `keys` — state updates are async,
      // so the closure's `keys` is still the pre-refresh snapshot here.
      // undefined when the read failed or the team went stale mid-refresh.
      return Array.isArray(k) ? k : k.keys || []
    } catch (e) {
      // Round-12: a stale switch's error must not land under the newer team's header
      if (orgIdRef.current === _teamAtCall) {
        setError(e)
        // #3520: the sessions read failed as part of the same Promise.all —
        // the card must render its retryable error arm, never a fabricated
        // empty list.
        setSessionsLoaded(false)
        // #3783 (review P2): Promise.all rejects both reads together, so a
        // failure here means the keys payload never landed. Record it, so the
        // connect gate resolves 'error' (retryable) instead of waiting on a
        // read that has already failed — the 'loading' arm has no failure exit,
        // which trapped the wizard until a full page reload.
        setKeysLoadError(
          (e && e.message) || 'Could not load your organization\u2019s API keys.')
      }
    }
  }

  // ── E6/E7: team + graph switcher (session JWT authed) ──
  // #2789: returns the loaded list (or null when not loaded) so the
  // paid-new-org success-return poll can wait for the webhook-provisioned org
  // to appear without a second /v1/organizations fetch.
  async function loadTeams() {
    const tok = sessionTokenRef.current
    if (!tok) return null
    try {
      // #3501: same-origin proxy; the `__Host-session` cookie authenticates.
      const res = await fetch(`${API_BASE}/v1/organizations`)
      if (res.ok) {
        const list = await res.json()
        // Round-12: a sign-out during this fetch must not resurrect the
        // previous user's team list after logout's setTeams([]).
        if (sessionTokenRef.current !== tok) return null
        setTeams(list)
        // Round-8: guard on orgIdRef (sync write, no render-closure race) —
        // the session-only landing's #1912 first-healthy pin (set before
        // completeLogin('')) / switchTeam / finishWelcomeLoads already set it,
        // so a multi-team reload must NOT clobber it with the first team.
        // #1912: skip suspended rows when auto-selecting — a suspended
        // membership must not become the default team (healthy teams stay
        // selectable).
        const firstSelectable = list.find((t) => !t.suspended_at)
        if (firstSelectable && !orgIdRef.current) {
          setCurrentOrgId(firstSelectable.org_id)
          orgIdRef.current = firstSelectable.org_id
        }
        return list
      }
    } catch { /* best-effort */ }
    return null
  }

  // #1875: fetch the invitee's pending invites when the account menu opens.
  async function loadPendingInvites() {
    if (!sessionTokenRef.current) return
    try {
      const res = await api('/v1/invites/pending', { useSession: true })
      setPendingInvites((res && res.invites) || [])
    } catch {
      // #1875 review P2: a transient load failure must NOT collapse to the
      // empty state (which hides real invites) — surface a retryable error.
      setPendingInvites((prev) => (prev && prev.length ? prev : [{ _loadError: 'Could not load invites — reopen the menu to retry' }]))
    }
  }

  async function acceptPendingInvite(inv) {
    setPendingInvitesBusy(inv.invitation_id)
    try {
      const res = await api(`/v1/invites/pending/${encodeURIComponent(inv.invitation_id)}/accept`, {
        method: 'POST', useSession: true,
      })
      setPendingInvites((prev) => (prev || []).filter((x) => x.invitation_id !== inv.invitation_id))
      setAccountMenuOpen(false)
      if (res?.org_id) { await loadTeams(); switchTeam(res.org_id) }
    } catch (e) {
      // #1875 review P2-1: a failed accept (free-cap / at-capacity / expired)
      // keeps the invite in the list and surfaces the API detail — it must
      // not silently vanish.
      setPendingInvites((prev) => (prev || []).map((x) =>
        x.invitation_id === inv.invitation_id ? { ...x, error: e?.message || 'Could not accept' } : x))
    } finally {
      setPendingInvitesBusy('')
    }
  }

  async function declinePendingInvite(inv) {
    setPendingInvitesBusy(inv.invitation_id)
    try {
      await api(`/v1/invites/pending/${encodeURIComponent(inv.invitation_id)}`, {
        method: 'DELETE', useSession: true,
      })
    } catch { /* best-effort — remove locally regardless */ }
    setPendingInvites((prev) => (prev || []).filter((x) => x.invitation_id !== inv.invitation_id))
    setPendingInvitesBusy('')
  }

  // #2789: open the create dialog in the RIGHT mode. The account-menu item
  // pre-checks the entitlement from the teams list (role + subscription_status
  // ride every /v1/organizations row), so a user already at the cap sees the
  // three-option dialog IMMEDIATELY — never after typing a name and being
  // rejected (the pre-#2789 gate-on-submit flow). A user with no owned free org
  // (including a pure collaborator) gets the ordinary name dialog.
  function openCreateTeamDialog() {
    // #2392 (a11y): capture the focus-restore anchor BEFORE the menu closes —
    // this item unmounts with the account menu under the dialog, so close hands
    // focus to the always-mounted blob trigger button instead.
    rememberRestoreTarget(createTeamRestoreRef, accountBlobBtnRef.current)
    const capped = ownedFreeOrgs[0] || null
    setCreateOrgName('')
    setCreateTeamError('')
    setCreateTeamPlan(newOrgDefaultPrice(team))
    setCreateTeamLimitOrgId(capped ? capped.org_id : '')
    setCreateTeamMode(capped ? 'limit' : 'name')
    setCreateTeamOpen(true)
    setAccountMenuOpen(false)
  }

  // #2789: "Upgrade current organization" — land on the Billing tab of the
  // owned free org the entitlement is about (the client pre-check's org, or the
  // server's `org_id`). Switch first when the user is on a different org.
  function upgradeCurrentOrg() {
    const target = createTeamLimitOrgId
    closeCreateTeam()
    if (target && target !== orgIdRef.current) switchTeam(target)
    setTab('billing')
  }

  // #2789: the dialog's third option — buy a subscription for an organization
  // that does not exist yet. Session-scoped (no team exists); the response
  // carries the PRE-MINTED team id, which rides the success URL as
  // ?new_org=<id> so the returning tab can switch to the org once the webhook
  // provisions it. An abandoned checkout leaves nothing behind and does not
  // consume the free-org allowance (nothing is created until payment).
  async function startNewOrgCheckout() {
    const name = normalizeOrgName(createOrgName)
    if (!name) { setCreateTeamError('Organization name required'); return }
    const nameErr = orgNameError(name)
    if (nameErr) { setCreateTeamError(nameErr); return }
    const priceId = createTeamPlan || newOrgDefaultPrice(team)
    if (!priceId) {
      setCreateTeamError('No paid plan is available right now — open the Billing tab or try again later.')
      return
    }
    setCreateTeamBusy(true)
    setCreateTeamError('')
    // Snapshot the CURRENT orgs BEFORE the popup opens (the return runs in
    // that popup's document, which cannot see this one's in-memory state).
    snapshotKnownOrgIds()
    try {
      const res = await api('/v1/billing/checkout/new-org', {
        method: 'POST', useSession: true,
        body: JSON.stringify({ name, price_id: priceId }),
      })
      // Mirror upgradeToPrice's popup handling (async-fetch-then-open is
      // popup-blocked in Firefox/Safari — surface it instead of no-opping).
      const win = window.open(res.checkout_url, '_blank')
      if (!win) {
        setCreateTeamError('Popup blocked — allow popups for this site and try again.')
        return
      }
      closeCreateTeam()
    } catch (e) {
      if (e?.code === 'one_free_org_limit') {
        // Defensive: the paid path is never entitlement-gated server-side; if a
        // future gate returns the structured code, show the gate rather than a
        // dead-end error.
        setCreateTeamLimitOrgId(e.orgId || '')
        setCreateTeamMode('limit')
      }
      setCreateTeamError(e?.message || 'Could not start checkout')
    } finally {
      setCreateTeamBusy(false)
    }
  }

  async function handleCreateTeam() {
    // #1877: create-team dialog submit — validation mirrors POST /v1/organizations
    // (≤64 chars, free text — spaces and dashes are fine). The organization's
    // ID is minted opaquely server-side and never derived from this name, so
    // there is nothing to slug: the name is display-only and renameable.
    // Keep this pattern identical to the sibling checkout path above and to
    // the server (`hosted_api.py` `_name_pattern`), or the two surfaces drift
    // and one of them rejects names the other accepts (#2779).
    // 402 → gated-on-click upgrade UX (the dialog explains "upgrade a team,
    // then create" — the new team doesn't exist until the gate passes).
    const name = normalizeOrgName(createOrgName)
    if (!name) { setCreateTeamError('Organization name required'); return }
    const nameErr = orgNameError(name)
    if (nameErr) { setCreateTeamError(nameErr); return }
    setCreateTeamBusy(true)
    setCreateTeamError('')
    try {
      const res = await api('/v1/organizations', {
        method: 'POST', useSession: true,
        body: JSON.stringify({ name }),
      })
      closeCreateTeam() // #2392 (a11y): also hands focus back to the blob trigger
      setCreateOrgName('')
      await loadTeams()
      if (res?.org_id) switchTeam(res.org_id)
    } catch (e) {
      if (e?.code === 'one_free_org_limit' || e?.status === 402) {
        // #2789: the server gate is authoritative and returns a STRUCTURED
        // detail ({"code":"one_free_org_limit", ...}). The dialog is driven by
        // the code — never by string-matching the detail. The 402 fallback
        // keeps older servers (bare string detail) working.
        setCreateTeamMode('limit')
        setCreateTeamLimitOrgId(e?.orgId || (ownedFreeOrgs[0]?.org_id ?? ''))
        setCreateTeamError(e?.code === 'one_free_org_limit' ? '' : (e?.message || ''))
        if (e?.code === 'one_free_org_limit') await loadTeams()
      } else {
        setCreateTeamError(e?.message || 'Could not create the organization')
      }
    } finally {
      setCreateTeamBusy(false)
    }
  }

  // #2323 (Option B): org-create step handler — the FIRST-org door. For a
  // teamless first-timer the submit PROVISIONS the org name-first via
  // tenant-provision (deterministic org_id, welcome key + demo seed land on
  // that one org — POST /v1/onboarding/team is no longer called for first
  // orgs; it stays as the entitlement-gated second-org lane). Accounts that
  // already hold an org never mint here (the step renders read-only). Name
  // REQUIRED (DE2E-3); claim-guard errors route to the claim card.
  async function handleWizardCreateOrg() {
    if (wizardOrgBusy) return  // #2361 review-r1 (Bug-2): double-submit guard
    const name = wizardOrgName.trim()
    const nameErr = orgNameError(name)
    if (nameErr) { setWizardOrgError(nameErr); return }
    // An account that already holds an org never mints via this step — a
    // stray submit on the read-only path just advances.
    if (Array.isArray(teams) && teams.length > 0) { setWizardStep(1); return }
    const url = wizardWebsite.trim()
    const siteError = url && validateWebsiteSeedInput({ url })
    if (siteError) { setWebsiteError(siteError); return }
    setWizardOrgBusy(true)
    setWizardOrgError('')
    try {
      const session = sessionRef.current
      // #3501/#4054: `sessionRef` holds the BFF profile — there is no
      // `access_token` on it (for the BFF session the browser holds none), and
      // `provisionInApp` now posts to the same-origin BFF route (`POST
      // /api/provision`), which attaches the server-held credential. The guard
      // is PRESENCE-only.
      if (!session) {
        setWizardOrgError('Your session ended — reload to sign in again.')
        return
      }
      const provisioned = await provisionInApp(session, name)
      if (!provisioned) {
        setWizardOrgError('Could not create your organization — try again.')
        return
      }
      if (provisioned && provisioned.routedAway) {
        // claim in flight / claimable anon team — the claim card owns the flow
        return
      }
      // Success: the ONE org exists, named by the user. welcomeKey is the
      // provisioned durable plaintext — shown once at the connect step (#2325),
      // never on this card. In-memory only (ADR-010); a mid-wizard reload
      // loses it and the connect step re-gates via the rows.
      setWizardOrgName('')
      // Pin the import, setup checkpoints and map to the same organization
      // before loadTeams can select a different, newly joined membership.
      if (provisioned.org_id) {
        orgIdRef.current = provisioned.org_id
        setCurrentOrgId(provisioned.org_id)
        if (url) void startOnboardingWebsite({ url, orgId: provisioned.org_id })
      }
      setWizardWebsite('')
      // #4370: the ONE write site for `welcomeKey` reads the shared predicate
      // too — belt to `provisionInApp`'s braces, so this state can never hold a
      // non-string even if a future producer hands one over. An empty value is
      // the deliberate fall-through: the connect step resolves the row the
      // provision just minted (`wizardExistingKeyAffordance`) and offers a
      // rotate, instead of embedding a non-key in the snippet.
      setWelcomeKey(revealablePlaintext(provisioned.api_key))
      setWelcomeOrgName(provisioned.org_name || name)
      setWelcomeGraphName(provisioned.graph_name || '')
      setWelcomeTeamReady(true)
      // Refresh memberships and alerts for the new team.
      await loadTeams().catch(() => {})
      refreshTeam('', undefined, teamRefreshSeqRef.current)
        .then((t) => { if (t && t.org_id) loadAlerts(t.org_id) })
        .catch(() => {})
      setWizardStep(1)
    } catch (e) {
      // #2323 (code-review): never leave the provisioning overlay + busy
      // button stuck on an unexpected rejection — surface + recover.
      setWizardOrgError((e && e.message) || 'Could not create your organization — try again.')
    } finally {
      setWizardOrgBusy(false)
      setWelcomeProvisioning(false)
    }
  }

  // #1997 (W1): fork-card step handler — checkpoint fork (changeable while
  // setup is open — #14907 stage 6 **OVERRIDES** the original set-once rule).
  // #3913
  // (owner ruling 2026-09-20): a BUILD pick records the fork and NOTHING else —
  // the build gate completes on the two acts the server OBSERVES
  // (harness-connected + first-points-filed), so no client step write is a
  // completion input. W8 #2004 replaced the placeholder catalog SOURCE with
  // the registry endpoint; the CARD still renders on a build pick. Fork
  // SEMANTICS are W2-owned — W1 renders the shell only.
  async function handleWizardFork(forkId) {
    setWizardForkBusy(true)
    setWizardForkPending(forkId)
    setWizardForkError('')
    try {
      // #2407: 'unsure' ("Not sure yet — decide later") is a fork-card ANSWER,
      // never a fork VALUE — the checkpoint op {fork_unsure_at: true} records
      // a server-stamped deferral WITHOUT consuming the fork value (fork
      // stays None → the card keeps asking + the completion gate refuses to
      // auto-close the org as 'self'). Repeat unsure picks re-stamp (200,
      // never a 409); a later explicit self/build pick is a fresh fork write.
      const body = forkId === 'unsure' ? { fork_unsure_at: true } : { fork: forkId }
      await api(`/v1/onboarding/state/checkpoint${onboardingTeamQ()}`, {
        method: 'POST', useSession: true,
        body: JSON.stringify(body),
      })
      if (forkId === 'unsure') {
        // no fork consumed — refresh so the projection carries fork_unsure_at
        // (the card's deferred hint + the Setup-guide fork row need it), then
        // advance straight to the DONE step (index 4, #3513 renumbered it from
        // 3) — a deferral sets up nothing, so it skips the connect step AND the
        // new Data-sources step (there is no catalog to show and no pick to
        // make).
        //
        // ⛔ AND THE LOCAL ECHO IS CLEARED (#14907 stage 6 final review, P2):
        // `write_fork_unsure_at` now supersedes an answer — the server clears
        // `fork` — so keeping `wizardForkChosen` would leave `wizardFork`
        // reading the answer the user just deferred, and the card would narrate
        // a choice that no longer exists.
        setWizardForkChosen('')
        refreshOnboarding().catch(() => {})
        setWizardStep(4)
        return
      }
      setWizardForkChosen(forkId)
      // #14907 stage 6: the answer is changeable while setup is unfinished, so a
      // successful write refreshes the projection — otherwise `onboarding.fork`
      // keeps the OLD value and a second change would render two options as the
      // current answer. Best-effort: the local `wizardForkChosen` already makes
      // the card correct, and a failed refresh must not turn a landed write into
      // an error.
      refreshOnboarding().catch(() => {})
      // #3913 (owner ruling 2026-09-20): a BUILD pick writes NO checkpoint step.
      // The catalog-presented mark that used to fire here was deleted with the
      // render-time effect — the build gate is the two acts the server OBSERVES
      // (harness-connected + first-points-filed), so picking a fork must not
      // record anything the gate could read. The catalog CARD still renders: a
      // build pick stays on the fork step (the chosen state shows it) and the
      // Continue button appears; a self pick advances to the connect step.
      if (forkId !== 'build') {
        setWizardStep(2)
      }
    } catch (e) {
      if (e?.status === 409) {
        // #14907 stage 6: the fork is no longer set-once — a 409 now means the
        // answer is FINAL, for one of TWO reasons: the Organization's setup is
        // complete, or it is compact and inherited its fork at creation
        // (`write_fork`'s CHANGEABLE_WHILE_OPEN gate refuses both). The sentence
        // must not pick one blind — the first cut said "Setup is finished" over
        // a compact org whose setup was not (review P1). Refresh so the card
        // renders the server truth; `forkAnswerChangeable` then locks the
        // options on the same facts.
        setWizardForkError("This Organization's answer is fixed, so it can no longer change.")
        refreshOnboarding().catch(() => {})
        setWizardStep(1)
      } else if (e?.status === 503) {
        setWizardForkError('The graph is temporarily unavailable — try again in a moment.')
      } else {
        setWizardForkError(e?.message || 'Could not save your choice — try again.')
      }
    } finally {
      setWizardForkBusy(false)
      setWizardForkPending('')
    }
  }

  // #3428 + #2937 (lane B3, owner-approved design 2026-09-14): the connect
  // step's advance NO LONGER WRITES the harness-connected checkpoint.
  //
  // The old handler POSTed `{step:'harness-connected'}` and then raised a
  // session-local "connected" flag, so the done step's connected copy was
  // produced by the CLICK and not by the graph. `harness-connected` therefore
  // carried two incompatible meanings: a fact the server observed, and a
  // user's assertion. The click could not distinguish "my agent is running and
  // has filed something" from "I pasted a command and hoped" — nor, on a
  // keyless leaf (#2937), from "I clicked with no key at all". Same defect
  // class this lane exists to kill: a gate that reports success without
  // running.
  //
  // There is now exactly ONE writer class — server-observed:
  //   - the agent-side onboarding instructions drive the checkpoint after
  //     tortoise_health passes (CLI harnesses, via REST), and
  //   - `_maybe_onboarding_auto_complete()` flips it server-side on the
  //     harness's first successful graph write — which is what covers Claude
  //     Desktop/Web, the REST-less group the human writer used to stand in for.
  //
  // The advance still ADVANCES: the user can always reach the dashboard, and
  // the done step now REPORTS what the server observed
  // (`serverHarnessConnected`) instead of what the click asserted. A
  // not-yet-connected user is therefore not trapped — they are told the truth,
  // pointed at the Setup guide, and the state resolves by itself the moment
  // their agent files its first memory.
  //
  // The refresh is what makes the honest branch report the freshest truth: a
  // user whose agent already checkpointed during the connect step (the normal
  // happy path) lands on the connected screen, because the refresh reads the
  // checkpoint the AGENT wrote.
  // #14907 WAVE 3 (DECISION 13) — ADVANCING WITHOUT A VERIFIED CONNECTION WARNS.
  //
  // The popup exists to help the user DEBUG, not to gate them: "Continue anyway"
  // is always offered, because a wizard that traps someone on a step whose
  // evidence the product may simply not have is worse than a partial state, and
  // an agent is often one restart away. The second route is the real point — a
  // prompt to hand the agent, because the agent is the only party that can see
  // the tools, the config and the error.
  //
  // The evidence is PER HARNESS (`harnessConnectionEvidence`), never the
  // Organization-wide `harness-connected` edge: that edge is filed off any
  // agent-credentialed write and records no harness, so using it here would
  // credit the harness the user happened to click — the exact claim #14918
  // spent eleven review cycles deleting.
  //
  // ⛔ ONE STATED DEPARTURE FROM THE LITERAL BRIEF, and why. The brief says the
  // popup appears when "no connection has been verified for the selected
  // harness"; for the three teach-human leaves (Claude Desktop, Claude Web,
  // ChatGPT) NO evidence can ever be verified — they have no recorder, and the
  // OAuth attribution that would give them one is explicitly the NEXT wave. A
  // literal reading therefore fires this warning on EVERY advance for every
  // those users, forever, including the ones whose connector works — an
  // interruption that is always wrong is one people learn to dismiss, and it
  // would be the page telling a user we cannot see them when the truth is that
  // we cannot see anyone there yet. So the warning is scoped to the harnesses
  // the product can actually observe (`HARNESS_RECORDER`), which is also the
  // only population the diagnostic prompt can help: its questions are "the
  // server entry, the key, or the restart", none of which a cloud connector
  // has. The STATUS STRIP (below) is scoped to the SAME population, for the same
  // reason: for a leaf nothing can observe, a line could only ever assert an
  // absence the projection cannot express.
  async function wizardHarnessContinue() {
    const epoch = wizardCheckEpoch.current
    setWizardConnectBusy(true)
    // Best-effort, matching every other refreshOnboarding call site: it only
    // sharpens the reading of the server projection, and the write that used to
    // justify a blocking error is gone.
    await refreshOnboarding().catch(() => {})
    if (epoch !== wizardCheckEpoch.current) return
    setWizardConnectBusy(false)
    // ⛔ #14907 wave 3 (code-review P2): only an arm that RENDERS the picker may
    // name a harness. The fork answer is changeable while setup is open and
    // `wizardHarnesses` is never cleared, so a tick made on the self arm survives
    // into the build and mint-cap arms — where the page shows no picker and no
    // harness at all — and the warning would say "We haven't seen Claude Code call
    // Tortoise yet" with the harness-setup diagnosis prompt (server entry, key,
    // restart), none of which a curl/SDK step has. Same defect class this file
    // names elsewhere: "names a harness the branch never offered".
    const pickerOnScreen = !isBuildFork && !capNotice
    const selected = pickerOnScreen ? wizardHarnesses : []
    // The projection the refresh ABOVE applied, not the one this closure closed
    // over — see `onboardingLatestRef`.
    const latest = onboardingLatestRef.current || onboarding
    // ⛔ #14907 wave 3 (code-review P1): NO PROJECTION READ = NO WARNING. `latest`
    // is null on first arrival before the GET lands AND, as this file records at
    // the strip below, on `refreshOnboarding`'s failure path — which leaves
    // `onboarding` null with `onboardingLoading` already false, so it is a stable
    // state, not a transient. `harnessConnectionEvidence(null, h)` is false for
    // every leaf, so without this guard every Continue claimed "we haven't seen
    // <H> call Tortoise yet" — a claim about the user's machine drawn from our own
    // missing data, which is the exact rule the status strip two screens later
    // states (and `recordingStateKnown` next door already honours). Advance
    // silently: the warning is only meaningful over data we actually read.
    // ⛔ AND THE GRAPH-DOWN ARM IS THE SAME ARM: the server serves the literal
    // `status: 'unavailable'` for a projection it could not read (graph down),
    // which is a projection we did not read — so it must not turn into "we have
    // not seen it" either.
    const read = latest && latest.status !== 'unavailable' ? latest : null
    if (!read) {
      setWizardPaused(false)
      setWizardStep(3)
      return
    }
    const unseen = selected
      .filter(h => canObserveHarness(h, wizardLocalLaneOn))
      .filter((h) => !harnessConnectionEvidence(read, h))
    if (unseen.length > 0) {
      // #2392 a11y: remember what had focus BEFORE the dialog opens, so dismissing
      // it returns the user there — not to <body>. Captured here because this is
      // the one place the dialog is opened, and at this instant the trigger (the
      // advance button) still owns focus.
      rememberFocusedTrigger(wizardAdvanceRestoreRef)
      setWizardAdvanceWarn({ names: unseen.map((h) => harnessDisplayName(h)) })
      return
    }
    setWizardPaused(false)
    setWizardStep(3)
  }
  // #14907 wave 3 (DECISION 12): the status strip's control — "asks the server
  // again". Same best-effort refresh the advance uses (it is the one read the
  // projection has), and the same busy flag, so the strip and the advance button
  // can never both be mid-flight.
  async function wizardRecheckConnection() {
    if (wizardConnectBusy) return
    const epoch = wizardCheckEpoch.current
    setWizardConnectBusy(true)
    await refreshOnboarding().catch(() => {})
    if (epoch === wizardCheckEpoch.current) setWizardConnectBusy(false)
  }
  // "Let me try again" — closes the dialog and STAYS on the step, re-reading the
  // server so the strip beside the blocks updates with the answer. ⛔ code-review
  // P2: it takes the same busy flag as Re-check — the two are different triggers
  // for ONE server read, so letting both fly is the race that flag exists to stop.
  async function wizardAdvanceWarningRetry() {
    // The guard runs BEFORE the close: closing first would dismiss the dialog on an
    // arm that does nothing else, which reads as a dead button.
    if (wizardConnectBusy) return
    setWizardAdvanceWarn(null)
    await wizardRecheckConnection()
  }
  // "Continue anyway" — closes the dialog and advances. Deliberately the same
  // three statements the clean path runs, so the two arms cannot drift.
  function wizardAdvanceWarningContinue() {
    setWizardAdvanceWarn(null)
    setWizardPaused(false)
    setWizardStep(3)
  }

  // #1998 fold-in (PR #2161 finding): the connect step must source a DURABLE
  // key — a bootstrap access credential stops authenticating within a day.
  // Mints via POST /v1/team/keys (the same endpoint the API Keys tab's create
  // uses — created_via 'provisioned', durable, counts vs max_api_keys).
  // #2246 (ADR-010): the mint rides the session JWT (rule 4 — mintKey sends
  // NO key header + pins ?org_id=); the session IS the authenticator — no
  // browser-held key is involved. #2297 POLICY A: the server POST
  // /v1/team/keys session lane IS owner/admin-gated (_require_owner_admin,
  // same as PATCH toggle since #1148) — this affordance renders only for
  // owner/admin, matching the server contract. The plaintext is shown ONCE —
  // the connect command embeds it (the reveal); afterwards the key is
  // managed/regenerable from the API Keys tab.
  // #3783 (review P2): the connect step's in-wizard recovery for an unresolved
  // keys read (a failed GET, or a wait that exceeded KEYS_LOAD_SLOW_MS). It
  // re-issues the same load the mount used, so a transient failure no longer
  // forces a page reload. Clearing the error flips the affordance back to the
  // wait state (the retry's own feedback); the nonce re-arms the wait bound.
  function wizardRetryKeysLoad() {
    resetKeysLoadUnresolved()
    loadAll('').catch(() => {})
  }

  async function wizardMintDurableKey() {
    if (wizardDurableBusy) return
    setWizardDurableBusy(true)
    setWizardDurableError('')
    setWizardDurableCapped(false)  // a retry re-reads the cap rather than trusting the last 402
    try {
      // Round-15 (P2) team pin (createKey pattern): resolve the ACTIVE team
      // explicitly so the mint lands on the onboarding org — a session JWT
      // alone resolves the first membership, wrong team for multi-team users.
      // #2246: mintKey rides the session JWT (rule 4) — no held key involved.
      const _teamAtCall = currentOrgId
      // #2325/#2333: name the mint org + date so every connect key is a
      // DISTINGUISHABLE row (the old fixed 'Setup command' label made
      // rotate/regenerate rows identical under the free cap of 2). The org
      // resolves like the CTA label's shownOrgName (welcome name right after
      // provision → pinned team → first membership) so the row name always
      // agrees with the org the key actually lands on (code-review P3).
      const orgForKey =
        (welcomeTeamReady && welcomeOrgName) ||
        (team && team.org_name) ||
        (Array.isArray(teams) && teams.length
          ? ((teams.find((t) => t.org_id === orgIdRef.current) || teams[0] || {}).org_name || '')
          : '') || ''
      const keyName = durableKeyName(orgForKey, new Date(), (Array.isArray(keys) ? keys : []).map((k) => k && k.name))
      // #2426: the connect-step mint is the embed surface — the wizard stays
      // Never-keys-only (decision 2), so wizardMintDurableKey sends NO expiry
      // param (mk.expires_at absent → the card/table read Never).
      const mk = await mintKey('', keyName)
      // #2326: a team switch during the POST must NOT silently swallow the
      // mint — surface it so the user isn't left believing connect produced
      // a usable key. The key was created on the PREVIOUS org (mintKey pinned
      // ?org_id= at call time); refresh the list so it shows there when the
      // user switches back, and re-gate this step.
      if (orgIdRef.current !== _teamAtCall) {
        // #2326 (code-review): a loadAll('') here would fetch the NEW team's
        // keys — the mint landed on the PREVIOUS org, which reloads its own
        // keys when the user switches back. Surface the error and re-gate.
        setWizardDurableError('The organization changed while the key was being created — the key was created on the previous organization. Switch back to it in the account menu to use it, or create another key here.')
        return
      }
      // #4359: the connect-step latch reads the SAME shared predicate as every
      // other reveal seam. A truthy-but-unrevealable 2xx (`42`, `{}`, `[]`,
      // `'   '`) used to be stored verbatim: the connect snippet embedded a
      // non-key, and the row-truth effect / revoke prefix-clear then ran
      // `wizardDurableKey.startsWith(...)` on it → `TypeError: …startsWith is
      // not a function`. The secret is unrecoverable, so refuse it and say so,
      // mirroring `createKey`. A previously-held plaintext is deliberately NOT
      // cleared (#2735 class: a failed attempt must never destroy a shown-once
      // key the user still holds).
      const plaintext = revealableMintPlaintext(mk)
      if (!plaintext) {
        // The remedy names the row this mint created: `keyName` is always set
        // here (unlike the create path's optional name), so pointing at "an
        // unlabeled key" would be false.
        setWizardDurableError(revealRefusalFor('new key\u2019s value') + ` The key may still have been created as \u201c${keyName}\u201d \u2014 open the API Keys tab to revoke it, then create another key here.`)
        await loadAll('').catch(() => {})
        return
      }
      setWizardDurableKey(plaintext)
      // #2246 (ADR-010): the durable key is NOT installed (no
      // localStorage/teamKeysRef/apiKey write — the browser never holds a
      // key). wizardDurableKey keeps it in-memory so the connect snippet can
      // embed it THIS session; a reload re-gates (rows-resolution shows the
      // new durable exists → 'rows-durable' gate copy) and re-minting burns
      // max_api_keys (free = 2) — the 402 handler routes to revoke+paste:
      // revoking frees a slot, while rotate cannot work at the cap (its
      // replacement mint rides the same capped route before the old row is
      // revoked).
      // Refresh the team keys/sessions lists (createKey precedent) so the new
      // durable row lands in keys[] — the API Keys tab shows it and future
      // durableConnectKey rows-resolution matches it.
      await loadAll('').catch(() => {})
    } catch (e) {
      // #1147: a tier-cap 402 is a LIMIT, not an error — #4353: the remedy
      // surfaced is REVOKE in the API Keys tab (a revoked row leaves the gate's
      // count, freeing a slot), never regenerate/rotate, whose replacement mint
      // rides this same capped route before the old row is revoked. Free tier
      // max_api_keys = 2. The remedy ends at the paste box, which for
      // owner/admin sits behind the disclosure (#2325 review P2) — open it so
      // the error's "paste a key you already have above" lands on a visible
      // field.
      if (e?.status === 402) {
        setWizardDurableCapped(true)  // this session's mint is capped (P2-7)
        setWizardShowPaste(true)
        setWizardDurableError(isBuildFork
          // #3218: the build-fork arm names only the API Keys tab route. It is
          // NOT the case that this branch has no paste row: the build fork's
          // step-2 no-key branch renders {wizardKeyAffordance}, which for an
          // owner/admin in mint mode resolves to wizardNoKeyAffordance and
          // renders the paste disclosure — opened by this handler. The copy
          // below is deliberately left byte-identical either way: whether it
          // should also name the paste escape is a product call, not this
          // gate's.
          // (Named by symbol, never by line number: a citation into this file
          // is a claim that re-stales on the next edit above it.)
          ? withLimitContact('You\'ve reached your plan\'s limit of API keys — free a slot in the API Keys tab, then create a key here.')
          : withLimitContact('You\'ve reached your plan\'s limit of API keys — revoke an existing key in the API Keys tab to free a slot, then create one here — or paste a key you already have above.'))
      } else {
        // #2246 (review) + #2297 POLICY A: reachable mint failures here are
        // the 402 cap above, a suspension 403, or transport — the server POST
        // /v1/team/keys session lane IS owner/admin-gated
        // (_require_owner_admin since #2297), so a member 403s server-side;
        // this handler's callers are owner/admin render-gated, matching the
        // server contract. A suspension 403 falls through to its own message.
        setWizardDurableError(e?.message || 'Could not create a new key — try again.')
      }
    } finally {
      setWizardDurableBusy(false)
    }
  }

  async function switchTeam(orgId) {
    // P3 (code-review): reset stale team-scoped state at the top so a rapid
    // switch never flashes the previous team's members/graphs, and record the
    // requested team as current for staleness guards.
    setCapNotice('') // #1147: a cap banner from the previous team must not stick
    // #4330 (review cycle 2, P2): its DIALOG sibling is team-scoped data too —
    // `upgradeNoticeFrom`'s numbered fallback reads this team's `max_api_keys`,
    // so a stale dialog notice would render the PREVIOUS team's limit under the
    // new team's header.
    setKeyModalCapNotice('')
    // #17585: invalidate any in-flight export or re-auth flow from the prior org
    // and clear org-scoped permission graph selection.
    exportReqRef.current += 1
    setExportDialog({
      open: false,
      orgId: '',
      orgName: '',
      graphId: null,
      graphName: '',
      format: 'tortoise',
      liveOnly: false,
      excludeEpisodic: false,
      busy: false,
      error: '',
      notice: '',
    })
    setPermGraphId('')
    setReauthOpen(false)
    setReauthReason('')
    pendingReauthRef.current = null
    reauthRetriedRef.current = false
    setNewKeyMatrix({
      mode: 'all',
      allCaps: { ...emptyCaps(), read: true, write: true, delete: true },
      graphs: {},
      spaces: {},
    })
    const prevOrgId = currentOrgId
    const prevMapRoute = mapRoute
    const prevMapHash = window.location.hash
    const rewroteMapHash = tab === 'map' && window.location.hash !== '#/map'
    const tok = sessionTokenRef.current
    if (!tok) return // Round-3: guard BEFORE wiping state — logout→apikey
                     // login must not blank the dashboard on a stale pick
    setMembers(null)
    setMembersStatus('loading')
    setGraphs([])
    setGraphsLoaded(false) // Round-27: per-team loaded flag — no '0' flash on switch
    setGraphsStatus('loading') // #1842 P2-1: mirror the membersStatus reset
    // C7 #2116: a team switch must not carry the previous team's open panel
    // (its keys are graph-bound to the OLD team) or a mounted one-time
    // plaintext across teams.
    graphPanelReqRef.current += 1 // invalidate any in-flight panel open
    setPanelGraphId(null)
    setPanelKeys(null)
    setPanelKeysStatus('closed')
    setGraphMsg('')
    setConfirmDeleteId(null)
    setDeleteConfirmTyped('')
    setEditingGraphId(null)
    graphRenameCancelRef.current = true // #2701: the unmount-blur must not fire a graph rename for the old team
    // #2304: trash state is team-scoped — never flash the previous team's
    // trash rows / rescue panel / notices under a fresh team.
    setTrash([])
    setTrashStatus('closed')
    setConfirmRestoreId(null)
    setTrashInspectId(null)
    setTrashInspect(null)
    setTrashMsg('')
    // #2728: the Configured-packs state is team-scoped on BOTH sides — the
    // home's selected graph id would 404 on the new team, and an open dialog
    // would keep editing the OLD team's graph. Bump the sequence so any
    // in-flight read is discarded.
    packsReqRef.current += 1
    packsHomeReqRef.current += 1
    setPacksGraphId(null)
    setPacksStatus('closed')
    setPacksBody(null)
    setPacksDraft([])
    setPacksError(null)
    setPacksNotice('')
    setPacksAddNs('')
    // The in-flight LOCK is part of the surface: a save whose `finally`
    // skipped its reset (the org moved under it) would otherwise leave this
    // flag true forever, and `saving` gates EVERY exit from the dialog —
    // backdrop, Escape and the Close button — so the next open would be a
    // dead, undismissable surface until a page reload.
    setPacksSaving(false)
    setPacksHomeGraphId(null)
    setPacksHomeStatus('idle')
    setPacksHomeBody(null)
    setMapRoute(null)
    mapRouteRef.current = null
    if (rewroteMapHash) {
      window.history.replaceState({ tab: 'map' }, '', '#/map')
    }
    setPacksHomeError(null)
    setRevealKey(null)
    setTeam(null)          // Fix B: clear key-scoped overview state too
    setStaleFired(false)   // #1858: reset the per-load stale latch on EVERY switch — incl. null→null from the terminal '—' state, where the reset effect's team dep doesn't fire
    setKeys([])
    setKeysLoaded(false)
    // #3783 (review P2): the previous team's keys-read failure (or a fired wait
    // bound) must not render as the NEW team's state before its loadAll lands —
    // and the bound must be RE-ARMED for that new read. `keysLoaded` is already
    // false here, so clearing the flags alone leaves the effect's deps
    // Object.is-equal: no re-run, no timer, and a hanging `loadAll('')` below
    // would sit on the wait state with the action forever unavailable (reachable
    // when the previous read already fired the bound, then the user switches
    // without retrying). The helper bumps the nonce, which is what makes the
    // effect below re-run and schedule a fresh timer.
    resetKeysLoadUnresolved()
    setSessions([])
    // #3520: same discipline as `setKeysLoaded(false)` above — a switch must
    // not inherit the previous team's "a sessions read landed" bit, or the
    // next team's failed read would render as an honest empty list.
    setSessionsLoaded(false)
    clearSessionDetail()          // #2002 (W6): a switch must never show the previous team's transcript
    setSessionDeletingId(null)
    setSessionsActionError(null)
    setBackupInfo(null)
    setBackupsStatus('loading') // #1923: mirror the backupInfo reset
    setNewKey(null)        // Round-16: the plaintext key card was shown once on the old team
    setNewKeyExpiresAt(null) // #2426: expiry echo rides the show-once card
    // #4429: `rotateOutcomes` is deliberately NOT cleared by a team switch —
    // the two clears that used to sit here are gone. A rotate is destructive
    // server-side and its response is the only delivery of the replacement's
    // plaintext, so an outcome retained for the team we are leaving must
    // outlive the switch: that retention IS the fix for a switch landing
    // mid-RTT (the old key is revoked, and the secret would otherwise be
    // destroyed with it). The outcome is team-keyed and renders only on the
    // team that owns it (`rotateOutcomeFor`), so it cannot leak into the new
    // team's header, and it is cleared on logout and on its own Copy & done.
    setNewKeyName('')      // key-label: a typed label must not leak onto another team's mint
    setShowRevokedKeys(false)
    setNewKeyExpiryDate('') // #2426: a picked Custom date must not leak onto another team's mint
    setEditingKeyId(null)  // key-label: close any in-flight inline rename across teams
    renameCancelRef.current = true // key-label: the unmount-blur must not fire a rename for the old team
    // #2195 (durable connect key): the wizard's minted/pasted durable key is
    // TEAM-scoped plaintext (minted under the old team's key). A switch must
    // drop it — otherwise the next empty org's connect step would embed the
    // previous org's durable key in its setup command (silent wrong-org
    // embed). Mirrors the setNewKey(null) plaintext-card convention above.
    setWizardDurableKey('')
    setWizardDurablePaste('')
    setWizardDurableError('')
    setWizardDurableCapped(false)  // review cycle 5 (item 8): the mint-402 flag is team-scoped too
    setWizardShowPaste(false)
    // #2246 (review, P1): welcomeKey is TEAM-scoped shown-once plaintext — a
    // switch must not leak the previous team's plaintext into the new team's
    // snippet/connect surfaces (welcomeKey feeds snippetKey, the re-entry/
    // first-data cards, and the connect gate). Same convention as the
    // wizardDurableKey drop above.
    setWelcomeKey('')
    // #2323 (code-review): drop the first-run labels with the team switch —
    // welcomeOrgName must never label a DIFFERENT team's header/step-1
    // summary after the user switches.
    setWelcomeOrgName('')
    setWelcomeGraphName('')
    setWelcomeTeamReady(false)
    setError('')
    setCurrentOrgId(orgId)
    orgIdRef.current = orgId
    // #14686: the alerts feed is TEAM-scoped, and the bell is now ALWAYS MOUNTED
    // in the header — before this change the feed only fed a panel that rendered
    // on the overview tab. Without this reset the bell reports the PREVIOUS
    // Organization's unresolved count, lists its episodes, and lets a decision
    // taken on one be written under the other's ledger key. The snooze's incident
    // gate (`effectiveSnoozedUntil`) bounds the damage but does NOT make a stale
    // read safe: an activity row's message can be shared across rules — a
    // `read_velocity` row names only the scope, and a `flag` row's message
    // repeated across rules until #14702 put the measured numbers in it — and an
    // ACTIVITY snooze keeps the whole period by design, so snoozing a stale org-A
    // row could hide org B's own rows for the period (review finding F2).
    //
    // ⚠️ THIS CARD USED TO SAY THE SNOOZE HAD NO INCIDENT GATE BY DESIGN. That is
    // false since #14694's read-side bound landed in `effectiveSnoozedUntil`: an
    // incident that HAPPENS after the snoozed instant re-opens, mirroring
    // `abuse.py::_episode_acknowledged`. The reset never depended on the gate
    // being absent — it is about which Organization the FEED describes.
    setAlerts([])
    setAlertsSaturated(false)
    setAlertsUnavailable(false)
    setAlertsLoaded(false)
    // #14694 (F5): the "a read was started" fact is per FEED GENERATION, so it is
    // reset with the settled one. If it survived, a switch whose re-read is itself
    // discarded by `loadAlerts`' guards would restore "Checking…" forever — the
    // exact defect the fact exists to close, reopened one window later.
    setAlertsRequested(false)
    loadAlerts(orgId)
    // #14686 (review finding, P3): `ackError` is cleared only when the NEXT
    // acknowledgement starts, and the panel renders it in the ledger branch
    // whenever no detail is open — so a refusal about Organization A's episode
    // would be announced as `role="alert"` inside Organization B's panel, with no
    // row and no way to clear it but re-attempting the action. It is the write
    // state of a feed this block is dropping, so it goes with the feed.
    setAckError(null)
    setAckPending(null)
    // #1893 (code-review P1): onboarding state is TEAM-scoped — the switch
    // must re-hydrate the NEW team's persisted scope, never the old team's.
    // The stale flag blocks the hydration effect until refreshOnboarding
    // resolves the new team's state; the scope latches + repos are reset so
    // the new team's repos load fresh (connected-flip effect below re-fires
    // loadRepos when reposLoadFailed/reposLoaded reset).
    onboardingStaleRef.current = true
    hydratedOrgIdRef.current = null
    scopeReadyRef.current = false
    scopeTouchedRef.current = { issues: false, docs: false }
    issuesScopeRef.current = { repos: [] }
    docsScopeRef.current = { repos: [], branches: {} }
    issuesPersistedJsonRef.current = '[]'
    docsPersistedJsonRef.current = '[]'
    issueAnalysisRef.current = ISSUE_ANALYSIS_DEFAULT_SETTINGS
    issueAnalysisChoiceRef.current = ISSUE_ANALYSIS_WINDOW_CHOICES.DAYS_90
    issueAnalysisPersistedJsonRef.current = ISSUE_ANALYSIS_DEFAULT_WIRE_JSON
    issueAnalysisRequestedJsonRef.current = ISSUE_ANALYSIS_DEFAULT_WIRE_JSON
    issueAnalysisTouchedRef.current = false
    issueAnalysisDirtyFieldsRef.current = {}
    analysisReadyRef.current = false
    hydratedAnalysisOrgIdRef.current = null
    setIssueAnalysis(ISSUE_ANALYSIS_DEFAULT_SETTINGS)
    setIssueAnalysisChoice(ISSUE_ANALYSIS_WINDOW_CHOICES.DAYS_90)
    setMemoryErrors((e) => (e.analysis ? { ...e, analysis: '' } : e))
    setReposLoadFailed(false)
    setReposLoaded(false)
    setReposList([])
    // #1893 (code-review P2): branchLists is NOT team-keyed and loadBranches
    // short-circuits on hasOwnProperty — without a reset, team B would reuse
    // team A's cached branches for colliding repo names (and the heal-persist
    // would write A's branch data into B's stored scope).
    setBranchLists({})
    setDocsScope({ repos: [], branches: {} })
    setIssuesScope({ repos: [] })
    try {
      // #2246 (ADR-010): team switches are session-only — the browser never
      // holds a per-team durable (teamKeysRef was deleted). Every team's reads
      // ride the session JWT; apiKey/apiKeyRef stay '' across switches so no
      // team-scoped snippet surface leaks a previous team's key material.
      if (orgIdRef.current !== orgId) return // stale — user switched again
      try {
        await refreshTeam('')
      } catch (e) {
        // #2167: the 401 re-mint is DELETED. The team read is session-authed
        // (switchTeam requires a session JWT), so a failure is a session/
        // network problem — the revert catch below re-attaches the previous
        // team (session-only on it; no key material to restore).
        throw e
      }
      if (orgIdRef.current !== orgId) return
      await Promise.all([loadAll(''), loadBackups('')])
      // #1893 (code-review P1): re-fetch the new team's onboarding state —
      // the stale flag set above clears only when refreshOnboarding resolves
      // (the scope hydration for the new team is blocked until then), and
      // the connected-flip effect re-loads the new team's repos.
      await refreshOnboarding().catch(() => {})
      // #1893 (code-review P2): if the refetch failed, the stale flag stays
      // set and hydration would be blocked indefinitely — bounded retry (one
      // re-issue after a short delay) so a transient failure recovers
      // in-session instead of until the next reload.
      if (onboardingStaleRef.current) {
        await new Promise((r) => setTimeout(r, 1500))
        if (orgIdRef.current === orgId) await refreshOnboarding().catch(() => {})
      }
      // members + graphs load via the currentOrgId effect (JWT team-scoped;
      // both loaders carry their own staleness guard).
    } catch (e) {
      if (orgIdRef.current === orgId) {
        // #2167/#2246 (revert re-frame): a failed switch never mints and
        // never blocks. Re-attach the PREVIOUS team session-only — no key
        // material exists to restore (the browser never holds keys), and the
        // slot is never rewritten by a switch.
        if (prevOrgId) {
          setCurrentOrgId(prevOrgId)
          orgIdRef.current = prevOrgId
          // A failed switch restores the PREVIOUS team — restore its map route
          // and hash too, but only while the switch-top rewrite is still the
          // live URL (a user navigation during the awaits owns the URL now).
          const ownsMapRewrite =
            rewroteMapHash && window.location.hash === '#/map' && mapRouteRef.current === null
          if (ownsMapRewrite) {
            setMapRoute(prevMapRoute)
            mapRouteRef.current = prevMapRoute
            if (prevMapHash && window.location.hash !== prevMapHash) {
              window.history.replaceState({ tab: 'map' }, '', prevMapHash)
            }
          } else if (
            !rewroteMapHash &&
            window.location.hash === prevMapHash &&
            mapRouteRef.current === null
          ) {
            setMapRoute(prevMapRoute)
            mapRouteRef.current = prevMapRoute
          }
          // The failed org's loadGraphs may have landed before the revert —
          // reset the graphs surface exactly as the switch top does so its
          // rows/ids are not rendered under the restored org.
          setGraphs([])
          setGraphsLoaded(false)
          setGraphsStatus('loading')
          // #14686 (review finding, P2): the switch-top reset is NOT enough here.
          // The failed Organization's feed read is fired at the switch top and
          // runs CONCURRENTLY with the `refreshTeam` call that is about to fail,
          // so it can LAND before this revert — and then `alerts` holds the
          // abandoned Organization's rows while the header says `prevOrgId`. The
          // org guard cannot help: it only decides whether a LATE read lands, not
          // whether an already-landed one should survive a change of Organization.
          // If the read below then fails, those rows stay for the session (nothing
          // polls), and both "we could not look" notices are gated on an EMPTY
          // feed — so the reader gets the wrong Organization's count and rows with
          // no notice and no `!` badge, and a snooze taken there is written into
          // the RESTORED Organization's ledger key.
          //
          // Reset exactly as the switch top does, then read once. `unavailable` is
          // NOT pre-set to true: the read below owns that answer, and it writes the
          // flag itself when it fails (`loadAlerts`), so the persistent state is
          // honest either way while the in-flight window behaves the same as the
          // happy path's.
          setAlerts([])
          setAlertsSaturated(false)
          setAlertsUnavailable(false)
          setAlertsLoaded(false)
          setAlertsRequested(false)
          loadAlerts(prevOrgId)
          setTeam(null)
          setStaleFired(false) // #1858: the revert re-attaches the previous team — clear the latch so the restored team's skeleton gets a fresh floor (team is already null here, so the reset effect won't fire)
          // #1893 (code-review P1): the revert re-attaches the PREVIOUS
          // team — its onboarding is the pre-switch object (still current),
          // so clear the switch-stale flag and let hydration re-run for the
          // restored team (the latches/repos were reset at switch top).
          onboardingStaleRef.current = false
          await refreshTeam('').catch(() => {})
          // Round-3: reload ALL key-scoped data for the reverted team —
          // otherwise keys/sessions/backups stay wiped until reload.
          await Promise.all([loadAll(''), loadBackups('')]).catch(() => {})
          // The feed was reset and re-read at the top of this arm, together with
          // the org re-attach — that single read is the one that counts, and a
          // second one here would double-fire for no gain.
        }
        setError(e)
      }
    }
  }


  // ── #300: graphs + members + backups (session JWT authed) ──
  // #8670 review P1: a HOISTED function declaration, not a `const`, on purpose.
  // The graph-delete background-inert flag (`graphDeleteArmed`) is declared
  // beside its effect, far ABOVE this line, because it is that effect's
  // dependency — and the flag has to model the card's WHOLE render gate, which
  // includes the role. Reading the `isOwnerAdmin` const from up there would be a
  // TDZ throw (the const is not initialized yet at that point in the render),
  // so the predicate is a hoisted declaration both sites share: `isOwnerAdmin`
  // for the render, and the flag for the effect's dependency.
  function roleIsOwnerAdmin() {
    const t = teams.find((x) => x.org_id === currentOrgId)
    return !!t && (t.role === 'owner' || t.role === 'admin')
  }
  function roleIsOwner() {
    const t = teams.find((x) => x.org_id === currentOrgId)
    return !!t && t.role === 'owner'
  }
  const isOwnerAdmin = roleIsOwnerAdmin()
  const isOwner = roleIsOwner()

  async function runExportRequest(spec) {
    if (!spec || !spec.orgId) return
    const reqSeq = ++exportReqRef.current
    setExportDialog((prev) => ({
      ...prev,
      open: true,
      orgId: spec.orgId,
      orgName: spec.orgName || prev.orgName || '',
      graphId: spec.graphId || null,
      graphName: spec.graphName || '',
      format: spec.format || 'tortoise',
      liveOnly: Boolean(spec.liveOnly),
      excludeEpisodic: Boolean(spec.excludeEpisodic),
      busy: true,
      error: '',
      notice: '',
    }))
    try {
      const outcome = await executeExportDownload(spec)
      if (exportReqRef.current !== reqSeq) return
      if (outcome.status === 'reauth_required') {
        if (reauthRetriedRef.current) {
          reauthRetriedRef.current = false
          setExportDialog((prev) => ({
            ...prev,
            busy: false,
            error: REAUTH_EXCEEDED_MESSAGE,
          }))
          return
        }
        reauthRetriedRef.current = false
        pendingReauthRef.current = { exportSpec: spec }
        setReauthReason('For security, sign in again before exporting your graph data.')
        // Suspend ExportDialog before opening ReauthDialog so ExportDialog's
        // background inertness does not lock out the header-mounted ReauthDialog.
        setExportDialog((prev) => ({ ...prev, open: false, busy: false, error: '' }))
        if (!identityInv && !identityLoading) {
          void fetchIdentity()
        }
        setReauthOpen(true)
        return
      }
      reauthRetriedRef.current = false
      if (outcome.status === 'ok') {
        setExportDialog((prev) => ({
          ...prev,
          busy: false,
          error: '',
          notice: `Export downloaded (${outcome.filename}).`,
        }))
      } else {
        setExportDialog((prev) => ({
          ...prev,
          busy: false,
          error: outcome.message || 'Export failed.',
        }))
      }
    } catch (err) {
      if (exportReqRef.current !== reqSeq) return
      setExportDialog((prev) => ({
        ...prev,
        busy: false,
        error: err?.message || 'Export failed — try again.',
      }))
    }
  }

  function openExportDialog(graph = null) {
    rememberFocusedTrigger(exportDialogRestoreRef)
    reauthRetriedRef.current = false
    setExportDialog({
      open: true,
      orgId: permissionsOrgId,
      orgName: currentOrgName,
      graphId: graph ? (canonicalGraphId(graph) || graph.graph_id) : null,
      graphName: graph ? (graph.name || graph.graph_id) : '',
      format: 'tortoise',
      liveOnly: false,
      excludeEpisodic: false,
      busy: false,
      error: '',
      notice: '',
    })
  }

  function openNewKeyModal({ graph = null } = {}) {
    rememberFocusedTrigger(keyModalRestoreRef)
    setKeyModalStage('form')
    setError('')
    setNewKeyName(graph ? `${graph.name || graph.graph_id} key` : '')
    setNewKeyExpiryPreset('30')
    setNewKeyExpiryDate('')
    setNewKeyWritesTo(KEY_GRAPH_ALL)
    setNewKeyReadsMode(KEY_READS_NONE)
    setNewKeyReadGraphIds([])
    const gid = graph ? canonicalGraphId(graph) : ''
    if (gid && gid !== 'default') {
      setNewKeyMatrix({
        mode: 'selected',
        allCaps: emptyCaps(),
        graphs: { [gid]: { ...emptyCaps(), read: true, write: true, delete: true } },
        spaces: {},
      })
    } else {
      setNewKeyMatrix({
        mode: 'all',
        allCaps: { ...emptyCaps(), read: true, write: true, delete: true },
        graphs: {},
        spaces: {},
      })
    }
    setKeyModalCapNotice(''); setKeyModalOpen(true)
  }

  async function loadGraphs(orgId) {
    const tok = sessionTokenRef.current
    if (!tok || !orgId) return
    // Drop a stale call before touching the shared sequence: a late call for
    // the PREVIOUS org must not invalidate the new org's in-flight load.
    if (orgIdRef.current !== orgId) return
    const seq = ++graphsLoadSeqRef.current
    // Background refreshes (key mint/revoke, graph create/delete, restore) keep
    // the loaded list visible; only an initial load or an error retry shows the
    // loading state.
    if (!graphsLoaded || graphsStatus === 'error') setGraphsStatus('loading')
    try {
      // #3501: same-origin proxy; the `__Host-session` cookie authenticates.
      const res = await fetch(`${API_BASE}/v1/graphs?org_id=${orgId}`)
      // #1842 P2-1: terminal state on failure — a non-200 (or a transport
      // error below) must not leave graphsStatus 'loading' forever.
      if (orgIdRef.current !== orgId || graphsLoadSeqRef.current !== seq) return
      if (!res.ok) {
        setGraphsStatus('error')
        return
      }
      const list = await res.json()
      if (orgIdRef.current === orgId) {
        if (graphsLoadSeqRef.current !== seq) return
        setGraphs(list)
        setGraphsLoaded(true) // Round-26
        setGraphsStatus('ok')
        // #2303: post-#2083 C7 reconciliation — loadGraphs is the single
        // funnel every graphs-list refresh passes through (deleteGraphRow,
        // createGraph, restore, team switch). A reloaded list that no
        // longer contains the open key-panel's graph (deleted here, in
        // another tab/session, or by a teammate) must drop the panel — a
        // dangling panelGraphId would otherwise keep the panel's keys
        // list/mint/revoke targeting a deleted graph. deleteGraphRow's
        // synchronous same-row close (below) covers the delete path; this
        // catches every other list-drop path that would strand the panel.
        if (panelGraphId && !list.some((x) => x.graph_id === panelGraphId || x.stable_id === panelGraphId)) closeGraphPanel()
      }
    } catch {
      // #1842 P2-1: transport/parse failure → terminal 'error', never eternal shimmer
      if (orgIdRef.current === orgId && graphsLoadSeqRef.current === seq) setGraphsStatus('error')
    }
  }

  async function createGraph() {
    const _teamAtCall = currentOrgId // Round-16: mutation identity guard — a switch mid-flight must not act on the previous team
    if (busy || !newGraphName.trim()) return
    // #2392 (a11y): capture the mint trigger (+ Create button, or the name
    // input when Enter submits) while it still owns focus — setBusy below
    // disables it and the browser drops focus to <body> before the reveal
    // modal mounts from the async response.
    rememberFocusedTrigger(revealRestoreRef)
    setBusy(true)
    setError('')
    try {
      const tok = sessionTokenRef.current
      if (!tok) throw new Error('No session')
      const res = await fetch(`${API_BASE}/v1/graphs`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ org_id: currentOrgId, name: newGraphName.trim() }),
      })
      const b = await res.json().catch(() => ({}))
      if (!res.ok) {
        if (res.status === 402) {
          // #4639: carry the STRUCTURED status so the banner's nudge gate
          // reads the 402 rather than guessing from the copy.
          setError({ message: withLimitContact(
            'Graph limit reached for this tier — upgrade to add more graphs.'), status: res.status })
          return
        }
        if (res.status === 409) {
          // C2 #2111: the provisioning service owns quota (409) — graph cap
          // OR API-key cap (the create mints the graph's first key; a full
          // key table rolls the graph back with a 409). The detail is
          // authoritative (plan §6.2 contract).
          // #5425: the server's detail carries the contact route; the FALLBACK
          // literal did not, so a 409 without a detail left the customer with
          // no way to talk to us.
          setError({ message: b.detail || withLimitContact('Graph limit reached — delete a graph or upgrade.'), status: res.status })
          return
        }
        throw new Error(b.detail || `HTTP ${res.status}`)
      }
      // C7 #2116 (surface 4): the C2 nested envelope carries the graph's
      // FIRST key one time ({graph, key, key_plaintext, revealed_once}). The
      // plaintext exists ONLY here — hash-only storage server-side — so the
      // reveal modal is the sole render, never a route (no show-key page).
      //
      // Round-16/#4370: the reveal latch carries the SAME identity guard the
      // rest of this handler applies. `switchTeam` clears `revealKey`, so a
      // stale continuation must not re-mount the PREVIOUS team's plaintext
      // under the new team's header (mintGraphKey already guards its latch).
      if (b && b.key_plaintext && orgIdRef.current === _teamAtCall) {
        // #4370: read the envelope through the SAME shared predicate as every
        // other reveal seam. A presence check (`if (b.key_plaintext)`) accepted
        // the truthy-but-unrevealable shapes (`42`, `{}`, `[]`, `'   '`), which
        // mounted the modal on a blank `.key-value` whose copy wrote
        // whitespace and then dismissed — destroying the only view of a live
        // key. The graph and its first key WERE created, so the honest outcome
        // is a refusal naming the key the user must revoke, never a blank modal.
        const plaintext = revealablePlaintext(b.key_plaintext)
        if (plaintext) {
          setRevealKey({
            plaintext,
            title: b.graph && b.graph.name ? `Graph ${b.graph.name} created` : 'Graph created',
          })
        } else {
          setError(revealRefusalFor('graph\u2019s first key\u2019s value') + ' The graph was created — open its key panel to revoke the key and mint a new one.')
        }
      }
      setNewGraphName('')
      await Promise.all([loadGraphs(currentOrgId), loadTeams()])
      // Round-16: bail if the user switched teams mid-flight
      if (orgIdRef.current !== _teamAtCall) return

    } catch (e) {
      // Round-18: a stale request's error must not land under the new team
      if (orgIdRef.current === _teamAtCall) setError(e)
    } finally {
      setBusy(false)
    }
  }

  // C7 #2116 — per-graph key panel actions (indicator 3). The panel is
  // owner/admin-managed (mirrors the members gate); mint + revoke ride the
  // session JWT like every management call (#2255 ADR-010 posture).
  async function openGraphPanel(graphId) {
    if (panelGraphId === graphId) { closeGraphPanel(); return }
    const seq = ++graphPanelReqRef.current
    setPanelGraphId(graphId)
    setPanelKeysStatus('loading')
    setPanelKeys(null)
    setGraphMsg('')
    setGraphKeyName('')
    const _teamAtCall = currentOrgId
    try {
      const rows = await graphKeysFor(currentOrgId, graphId)
      if (graphPanelReqRef.current !== seq || orgIdRef.current !== _teamAtCall) return // stale open/team
      setPanelKeys(rows)
      setPanelKeysStatus('ok')
    } catch {
      if (graphPanelReqRef.current === seq && orgIdRef.current === _teamAtCall) setPanelKeysStatus('error')
    }
  }

  function closeGraphPanel() {
    setPanelGraphId(null)
    setPanelKeys(null)
    setPanelKeysStatus('closed')
    setGraphMsg('')
    setGraphKeyName('')
  }

  // GET /v1/team/keys?org_id=…&graph_id=… (the server-side per-graph filter
  // — C3 #2112). Mirrors loadKeys' api() call shape.
  async function graphKeysFor(orgId, graphId) {
    if (!orgId || !graphId) return []
    const q = `?org_id=${encodeURIComponent(orgId)}&graph_id=${encodeURIComponent(graphId)}`
    const data = await api(`/v1/team/keys${q}`, { useSession: true })
    const rows = Array.isArray(data) ? data : (data && data.keys) || []
    return rows
  }

  // Per-graph mint → POST /v1/team/keys {graph_id, scopes} (scoped session
  // mint; scopes are the data-plane pair — graphs.js GRAPH_KEY_SCOPES). The
  // response's .key plaintext is shown ONCE in the reveal modal.
  async function mintGraphKey() {
    const gid = panelGraphId
    if (!gid || graphBusy) return
    // #2392 (a11y): capture the panel-mint trigger (+ Mint key button, or
    // the key-name input on Enter) while it still owns focus — graphBusy
    // disables it mid-flight and focus drops to <body> before the reveal
    // modal mounts.
    rememberFocusedTrigger(revealRestoreRef)
    // P2-1 (review): capture the open-sequence at OPERATION START — a panel
    // open landing during the mint POST (before the refresh) must also
    // invalidate the refresh's write.
    const seq = graphPanelReqRef.current
    setGraphBusy(true)
    setGraphMsg('')
    const _teamAtCall = currentOrgId
    try {
      const q = `?org_id=${encodeURIComponent(currentOrgId)}`
      const resp = await api(`/v1/team/keys${q}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        useSession: true,
        body: JSON.stringify(graphMintBody(gid, graphKeyName)),
      })
      // #4370: the per-graph mint latches through the SAME shared predicate as
      // every other reveal seam. `resp && (resp.key || resp.api_key)` accepted
      // the truthy-but-unrevealable shapes (`42`, `{}`, `[]`, `'   '`), which
      // mounted the modal on a blank `.key-value` whose copy wrote whitespace
      // and then dismissed — destroying the only view of a live key. The row IS
      // created server-side, so REFRESH BEFORE surfacing (the list is the only
      // place the user can find and revoke it) and use the same refusal contract
      // as the sibling seams, not a divergent `throw` (D2).
      const plaintext = revealableMintPlaintext(resp)
      if (!plaintext) {
        if (orgIdRef.current !== _teamAtCall) return
        await refreshPanelAndCounts(gid, seq)
        if (orgIdRef.current !== _teamAtCall) return
        setGraphMsg(revealRefusalFor('new key\u2019s value') + ' Refresh the list and revoke the unused key you just created.')
        return
      }
      if (orgIdRef.current !== _teamAtCall) return
      setGraphKeyName('')
      setRevealKey({ plaintext, title: `Key for ${graphNameFor(gid) || 'graph'} created` })
      await refreshPanelAndCounts(gid, seq)
    } catch (e) {
      if (orgIdRef.current === _teamAtCall) {
        const detail = e && e.detail ? e.detail : (e && e.message)
        setGraphMsg(detail || 'Could not mint key — try again.')
      }
    } finally {
      setGraphBusy(false)
    }
  }

  async function refreshPanelAndCounts(gid, seq) {
    // P2-4 (review): a mint/revoke refresh is panel-scoped — a slower
    // refresh must not clobber a NEWER panel open. seq is captured at the
    // OPERATION start (mint/revoke), so a panel open during the mutation
    // await also invalidates this refresh's write. Guard team + seq.
    const _teamAtCall = currentOrgId
    const rows = await graphKeysFor(currentOrgId, gid).catch(() => null)
    if (graphPanelReqRef.current !== seq || orgIdRef.current !== _teamAtCall) return
    if (rows) { setPanelKeys(rows); setPanelKeysStatus('ok') }
    loadGraphs(currentOrgId) // key_count column refresh
  }

  function graphNameFor(gid) {
    const g = (graphs || []).find((x) => x.graph_id === gid || x.stable_id === gid)
    return g ? g.name : ''
  }

  // Panel revoke — window.confirm names the row (mirrors the API-Keys
  // revokeKey UX: name · prefix · created). Owner/admin-only render gate.
  async function revokePanelKey(keyId) {
    const seq = graphPanelReqRef.current // P2-1: op-start seq (see mintGraphKey)
    const row = (panelKeys || []).find((k) => (k.id || k.key_id) === keyId)
    // #2246 (PM-1): name · prefix · created — the confirm identifies the key
    // that stops working (mirrors the API-Keys revokeKey UX).
    if (!confirm(`Revoke ${keyRowDisclosure(row, 'this graph key')}? Applications using it will stop working.`)) return
    setGraphMsg('')
    const _teamAtCall = currentOrgId
    try {
      // #2230: pin the SELECTED team on the panel revoke (session mode) —
      // the panel lives on the Graphs tab whose keys are per-graph rows of
      // the selected team; without the pin the server resolves the session
      // team from memberships[0], so a multi-membership user on a non-first
      // team 403s revoking their own panel key (same shape revokeKey had —
      // #2230). Key-mode (no session JWT) stays unpinned.
      const q = (sessionTokenRef.current && _teamAtCall) ? `?org_id=${encodeURIComponent(_teamAtCall)}` : ''
      await api(`/v1/team/keys/${keyId}${q}`, { method: 'DELETE', useSession: true })
      if (orgIdRef.current !== _teamAtCall) return
      await refreshPanelAndCounts(panelGraphId, seq)
    } catch (e) {
      if (orgIdRef.current === _teamAtCall) {
        const detail = e && e.detail ? e.detail : (e && e.message)
        setGraphMsg(detail || 'Could not revoke key — try again.')
      }
    }
  }

  // #2701: rename a graph's display name — the inline-edit commit (Enter
  // or blur; Escape cancels via graphRenameCancelRef). Mirrors renameKey's
  // contract: PATCH /v1/graphs/{id} with ONLY {name} (never echo stale row
  // fields — a rename must not touch recording/auth state), optimistic local
  // update with revert-on-error into the page-level banner, and the #2230
  // team pin captured at call (a mid-flight switch must not rename the new
  // team's row nor land the error under the wrong header). Server: session
  // owner/admin or a team:manage key; 409 on a live-name conflict.
  async function renameGraph(graphId, name) {
    const _teamAtCall = currentOrgId
    setEditingGraphId(null)
    setError('')
    const next = (name || '').trim()
    if (!next) {
      setError('Graph name can\'t be empty.')
      return
    }
    const cur = graphs.find((g2) => g2.graph_id === graphId)
    // No-op guard: also dedupes the Enter→blur double-fire (blur after Enter
    // sees the name already applied via the optimistic update's re-render).
    if (!cur || (cur.name || '') === next) return
    const prev = cur.name || ''
    setGraphs((gs) => gs.map((x) => x.graph_id === graphId ? { ...x, name: next } : x))
    try {
      const q = (sessionTokenRef.current && _teamAtCall) ? `?org_id=${encodeURIComponent(_teamAtCall)}` : ''
      const updated = await api(`/v1/graphs/${encodeURIComponent(graphId)}${q}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        useSession: true, // rename is owner/admin-managed (session JWT — mirror key management)
        body: JSON.stringify({ name: next }),
      })
      if (orgIdRef.current !== _teamAtCall) return // stale switch — don't touch the new team's state
      if (updated && (updated.graph_id || updated.name)) {
        // Reconcile with the server echo (it strips the name) — the row's
        // sort position updates via sortedGraphRows at render.
        setGraphs((gs) => gs.map((x) => x.graph_id === graphId
          ? { ...x, name: (typeof updated.name === 'string' ? updated.name : next) }
          : x))
      }
    } catch (e) {
      if (orgIdRef.current !== _teamAtCall) return // stale switch — error belongs to the old team
      setGraphs((gs) => gs.map((x) => x.graph_id === graphId ? { ...x, name: prev } : x))
      setError((e && e.message) || 'Couldn\'t rename the graph — try again.')
    }
  }

  // #2650: per-graph session-recording override — the human Graphs-tab surface
  // for the C6 #2115 / #2302 setting. Mirrors renameGraph's contract: PATCH
  // /v1/graphs/{id} with ONLY {recording} (never echo stale row fields — a
  // recording change must not touch the name/auth state), optimistic local
  // update with revert-on-error into the page-level banner, and the #2230
  // team pin captured at call (a mid-flight switch must not flip the new
  // team's row nor land the error under the wrong header). Server: session
  // owner/admin or a team:manage key; the body is strict true|false|null
  // (null = clear the override and inherit the team default).
  async function setGraphRecording(graphId, nextState) {
    const _teamAtCall = currentOrgId
    setError('')
    const cur = graphs.find((g2) => g2.graph_id === graphId)
    if (!cur) return
    // Optimistic update in the server's own value space (bool | null).
    const next = graphRecordingBody(nextState).recording
    const prevState = graphRecordingState(cur)
    const prev = prevState === 'inherit' ? null : prevState === 'on'
    if (prev === next) return
    setGraphs((gs) => gs.map((x) => x.graph_id === graphId ? { ...x, recording: next } : x))
    try {
      const q = (sessionTokenRef.current && _teamAtCall) ? `?org_id=${encodeURIComponent(_teamAtCall)}` : ''
      const updated = await api(`/v1/graphs/${encodeURIComponent(graphId)}${q}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        useSession: true, // recording is owner/admin-managed (session JWT — mirror rename/key management)
        body: JSON.stringify({ recording: next }),
      })
      if (orgIdRef.current !== _teamAtCall) return // stale switch — don't touch the new team's state
      // Reconcile with the server echo. The recording-only PATCH keeps the
      // pre-#2701 {graph_id, recording} shape, so `recording` is authoritative
      // when present (a false/absent field must not be read as success).
      if (updated && updated.graph_id === graphId && 'recording' in updated) {
        const echoed = updated.recording === true ? true
          : updated.recording === false ? false : null
        setGraphs((gs) => gs.map((x) => x.graph_id === graphId ? { ...x, recording: echoed } : x))
      }
    } catch (e) {
      if (orgIdRef.current !== _teamAtCall) return // stale switch — error belongs to the old team
      setGraphs((gs) => gs.map((x) => x.graph_id === graphId ? { ...x, recording: prev } : x))
      setError((e && e.message) || 'Couldn\'t change recording for this graph — try again.')
    }
  }

  // #15816: per-graph automatic memory injection override (Org ceiling).
  async function setGraphAutoInject(graphId, nextState) {
    const _teamAtCall = currentOrgId
    setError('')
    const cur = graphs.find((g2) => g2.graph_id === graphId)
    if (!cur) return
    const next = graphAutoInjectBody(nextState).auto_inject
    const prevState = graphAutoInjectState(cur)
    const prev = prevState === 'inherit' ? null : prevState === 'on'
    if (prev === next) return
    setGraphs((gs) => gs.map((x) => x.graph_id === graphId ? { ...x, auto_inject: next } : x))
    try {
      const q = (sessionTokenRef.current && _teamAtCall) ? `?org_id=${encodeURIComponent(_teamAtCall)}` : ''
      const updated = await api(`/v1/graphs/${encodeURIComponent(graphId)}${q}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        useSession: true,
        body: JSON.stringify({ auto_inject: next }),
      })
      if (orgIdRef.current !== _teamAtCall) return
      if (updated && updated.graph_id === graphId && 'auto_inject' in updated) {
        const echoed = updated.auto_inject === true ? true
          : updated.auto_inject === false ? false : null
        setGraphs((gs) => gs.map((x) => x.graph_id === graphId ? { ...x, auto_inject: echoed } : x))
      }
    } catch (e) {
      if (orgIdRef.current !== _teamAtCall) return
      setGraphs((gs) => gs.map((x) => x.graph_id === graphId ? { ...x, auto_inject: prev } : x))
      setError((e && e.message) || 'Couldn\'t change memory injection for this graph — try again.')
    }
  }

  // ── #2728: Configured packs — read/close/save ──────────────────────────
  //
  // Per-graph pack selection is the MANAGEMENT plane (`GET`/`PUT
  // /v1/graphs/{graph_id}/packs`): owner/admin (session) may write; any member
  // may read. The dialog edits the WHOLE desired set locally and saves once —
  // the API is a full desired-state replace with `expected_revision`, so a
  // per-row PATCH would neither match the contract nor give the user one
  // reviewable change (one audit record) per save.
  async function loadGraphPacks(graphId, trigger) {
    const _teamAtCall = currentOrgId
    const seq = ++packsReqRef.current
    if (trigger) rememberRestoreTarget(packsTriggerRef, trigger)
    else cancelDeferredRestore(packsTriggerRef)
    setPacksGraphId(graphId)
    setPacksStatus('loading')
    setPacksError(null)
    setPacksNotice('')
    setPacksAddNs('')
    try {
      const q = _teamAtCall ? `?org_id=${encodeURIComponent(_teamAtCall)}` : ''
      const body = await api(`/v1/graphs/${encodeURIComponent(graphId)}/packs${q}`, { useSession: true })
      if (seq !== packsReqRef.current || orgIdRef.current !== _teamAtCall) return
      setPacksBody(body)
      setPacksDraft(draftFromBody(body))
      setPacksStatus('ok')
    } catch (e) {
      if (seq !== packsReqRef.current || orgIdRef.current !== _teamAtCall) return
      setPacksError(packErrorState(e))
      setPacksStatus('error')
    }
  }

  // The Settings home's count line. A FAILED read must never render as "0
  // active packs" — this graph's remove-all state is legitimate, so an error
  // and an empty set are indistinguishable in a bare count. The sequence guard
  // is the same one `loadGraphPacks` carries: the selector can move while a
  // read is in flight, and the LAST-RESOLVING response must not be the one on
  // screen (a large graph's pack read is materially slower than a small one).
  async function loadPacksSummary(graphId) {
    const _teamAtCall = currentOrgId
    const seq = ++packsHomeReqRef.current
    setPacksHomeStatus('loading')
    setPacksHomeError(null)
    try {
      const q = _teamAtCall ? `?org_id=${encodeURIComponent(_teamAtCall)}` : ''
      const body = await api(`/v1/graphs/${encodeURIComponent(graphId)}/packs${q}`, { useSession: true })
      if (seq !== packsHomeReqRef.current || orgIdRef.current !== _teamAtCall) return
      setPacksHomeBody(body)
      setPacksHomeStatus('ok')
    } catch (e) {
      if (seq !== packsHomeReqRef.current || orgIdRef.current !== _teamAtCall) return
      setPacksHomeBody(null)
      setPacksHomeError(packErrorState(e).message)
      setPacksHomeStatus('error')
    }
  }

  function closePacksModal() {
    packsReqRef.current += 1 // cancel any in-flight read for this dialog
    setPacksGraphId(null)
    setPacksStatus('closed')
    setPacksBody(null)
    setPacksDraft([])
    setPacksError(null)
    setPacksNotice('')
    setPacksAddNs('')
    // #2577: release the background inert BEFORE restoring focus — a trigger
    // inside a still-inert subtree cannot take focus (the effect cleanup
    // re-runs the same one-shot release harmlessly).
    if (packsInertRef.current) packsInertRef.current()
    deferRestoreFocus(packsTriggerRef)
  }

  // After a successful save the PUT response's revision is THIS write's own
  // bump, so it can never tell us whether an out-of-band writer also moved the
  // set (the marker does not move for `POST /v1/packs/manifests` or an import
  // restore). Only a FRESH read can, so the success path re-reads and compares
  // the revision it saved against the revision it now sees. Reusing the PUT
  // response here instead would fire the "changed again since" branch on every
  // save a user can perform — Save is only enabled when the draft is dirty,
  // which is exactly the case the server bumps (expected -> expected + 1).
  async function recheckPacksAfterSave(graphId, savedRevision, seq, teamAtCall) {
    try {
      const q = teamAtCall ? `?org_id=${encodeURIComponent(teamAtCall)}` : ''
      const fresh = await api(`/v1/graphs/${encodeURIComponent(graphId)}/packs${q}`, { useSession: true })
      if (seq !== packsReqRef.current || orgIdRef.current !== teamAtCall) return
      if (!revisionMovedAfterSave(savedRevision, fresh)) return
      setPacksNotice(`Saved — but this graph's packs have changed again since (now at revision ${fresh.revision}). Reload to see the current set.`)
    } catch {
      // The SAVE succeeded; a failed re-read must never turn it into an error
      // state or retract the success notice.
    }
  }

  // Save the whole draft. On a 409 the dialog keeps the user's edits and
  // offers Reload — a silent last-write-win would erase the other admin's
  // change, which is exactly what `expected_revision` exists to prevent.
  async function saveGraphPacks() {
    if (!packsBody || !packsGraphId) return
    const _teamAtCall = currentOrgId
    const graphId = packsGraphId
    const expected = packsBody.revision
    const seq = packsReqRef.current
    setPacksSaving(true)
    setPacksError(null)
    setPacksNotice('')
    try {
      const q = _teamAtCall ? `?org_id=${encodeURIComponent(_teamAtCall)}` : ''
      const saved = await api(`/v1/graphs/${encodeURIComponent(graphId)}/packs${q}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        useSession: true,
        body: JSON.stringify(packSaveBody(packsDraft, expected)),
      })
      if (orgIdRef.current !== _teamAtCall) return
      setPacksBody(saved)
      setPacksDraft(draftFromBody(saved))
      setPacksAddNs('')
      setPacksNotice('Saved — new extraction on this graph uses the set above.')
      // The Settings home keeps its OWN read of this graph (the count line must
      // render without the dialog open), so the save has to feed it too — or the
      // home keeps describing the PRE-save set until a tab switch re-reads it.
      // The PUT response is the same payload shape as the GET, so no second hop.
      if (graphId === packsHomeGraphId) {
        setPacksHomeBody(saved)
        setPacksHomeStatus('ok')
        setPacksHomeError(null)
      }
      void recheckPacksAfterSave(graphId, saved.revision, seq, _teamAtCall)
    } catch (e) {
      if (orgIdRef.current !== _teamAtCall) return
      setPacksError(packErrorState(e))
    } finally {
      // UNGUARDED on purpose. This flag is a LOCK, not a message: `saving`
      // disables Close, the backdrop handler and Escape, so a lock left set is
      // a dialog that cannot be dismissed at all. A flag set by THIS
      // invocation is safe to clear whatever team the app is on now — the
      // sibling long-running handlers in this file (`setGraphBusy(false)` in
      // deleteGraphRow/restoreTrashRow) reset unconditionally for the same
      // reason. Team-switch state is handled by the reset block in switchTeam.
      setPacksSaving(false)
    }
  }

  // Delete a CUSTOM graph (indicator 4). The default graph row never shows
  // the action (graphs.js graphCanDelete — its 🗑 renders disabled) and the
  // server 403s the default as a code guard. #2701: the row's 🗑 opens a
  // type-to-confirm modal (deleteConfirmTyped must equal the literal word
  // "delete" — the destructive gate); confirmDeleteId = the modal-open row.
  async function deleteGraphRow(graphId) {
    const _teamAtCall = currentOrgId
    if (!graphId || !currentOrgId) return
    setGraphBusy(true)
    // #2301: delete errors surface PAGE-LEVEL. graphMsg renders only inside
    // the open key panel (mint/revoke — panel-bound actions), so a failed
    // DELETE with the panel closed would vanish there. The global error
    // banner is the same sink createGraph (402/409/generic) and revokeKey
    // use — destructive graph/row actions stay legible wherever they run.
    setError('')
    try {
      const tok = sessionTokenRef.current
      if (!tok) throw new Error('No session')
      // Raw fetch, not api(): DELETE /v1/graphs returns 204 no-body and
      // api() always calls res.json() (would throw on the empty body).
      const q = `?org_id=${encodeURIComponent(currentOrgId)}`
      const res = await fetch(`${API_BASE}/v1/graphs/${encodeURIComponent(graphId)}${q}`, {
        method: 'DELETE',
      })
      if (!res.ok) {
        const b = await res.json().catch(() => ({}))
        throw new Error(b.detail || `HTTP ${res.status}`)
      }
      if (orgIdRef.current !== _teamAtCall) return
      // #8670 review P3 (recorded, not changed): a SUCCESS deliberately does NOT
      // route through `graphDeleteClose()`. The opener is this row's own 🗑, which
      // `loadGraphs` below removes — restoring focus synchronously here would aim
      // it at a node that is about to unmount (focus falls to <body> anyway) and
      // the deferred pattern is only needed on paths where the opener SURVIVES.
      // The user-dismissal paths (Cancel / backdrop / Escape) do restore, via
      // `graphDeleteClose`. What matters for `inert` — the release — happens
      // either way: the flag flips, so the effect cleanup runs it.
      setConfirmDeleteId(null)
      setDeleteConfirmTyped('')
      if (panelGraphId === graphId) closeGraphPanel()
      await Promise.all([loadGraphs(currentOrgId), loadTeams()]) // count meter refresh
      if (isOwnerAdmin) await loadTrash(currentOrgId) // the row just entered the trash
    } catch (e) {
      // #2301: failure keeps the row ARMED (Delete/Cancel = retry/escape)
      // and lands the reason in the page-level banner — visible with the
      // key panel open or closed.
      if (orgIdRef.current === _teamAtCall) setError(e.message || 'Could not delete graph — try again.')
    } finally {
      setGraphBusy(false)
    }
  }

  // #2304: team trash (owner/admin). GET /v1/graphs/trash — the recovery
  // window surface. Non-owner members never call it (server 403s); the
  // section only renders for isOwnerAdmin.
  async function loadTrash(orgId) {
    const tok = sessionTokenRef.current
    if (!tok || !orgId || !isOwnerAdmin) return
    setTrashStatus('loading')
    try {
      const res = await fetch(`${API_BASE}/v1/graphs/trash?org_id=${orgId}`)
      if (!res.ok) {
        if (orgIdRef.current === orgId) setTrashStatus('error')
        return
      }
      const list = await res.json()
      if (orgIdRef.current === orgId) {
        setTrash(Array.isArray(list) ? list : [])
        setTrashStatus('ok')
      }
    } catch {
      if (orgIdRef.current === orgId) setTrashStatus('error')
    }
  }

  // Full restore (owner/admin). 409 (live name conflict) and 410 (purged)
  // ride the server detail straight to the inline notice.
  async function restoreTrashRow(graphId) {
    const _teamAtCall = currentOrgId
    if (!graphId || !currentOrgId) return
    setGraphBusy(true)
    setTrashMsg('')
    try {
      const tok = sessionTokenRef.current
      if (!tok) throw new Error('No session')
      const q = `?org_id=${encodeURIComponent(currentOrgId)}`
      const res = await fetch(`${API_BASE}/v1/graphs/trash/${encodeURIComponent(graphId)}/restore${q}`, {
        method: 'POST',
      })
      const body = await res.json().catch(() => ({}))
      if (!res.ok) {
        throw new Error(body.detail || `HTTP ${res.status}`)
      }
      if (orgIdRef.current !== _teamAtCall) return
      const name = body.name || 'graph'
      setConfirmRestoreId(null)
      setTrashInspectId(null)
      setTrashInspect(null)
      setTrashMsg(`"${name}" restored. Mint fresh keys for it under Keys.`)
      await Promise.all([loadGraphs(currentOrgId), loadTrash(currentOrgId)])
    } catch (e) {
      if (orgIdRef.current === _teamAtCall) setTrashMsg(e.message || 'Could not restore graph — try again.')
    } finally {
      setGraphBusy(false)
    }
  }

  // Read-only rescue view (owner/admin): artifact-side metadata for one
  // trash row — never touches the quarantined namespace.
  async function inspectTrashRow(graphId) {
    const _teamAtCall = currentOrgId
    if (!graphId || !currentOrgId) return
    setGraphBusy(true)
    setTrashMsg('')
    try {
      const tok = sessionTokenRef.current
      if (!tok) throw new Error('No session')
      const q = `?org_id=${encodeURIComponent(currentOrgId)}`
      const res = await fetch(`${API_BASE}/v1/graphs/trash/${encodeURIComponent(graphId)}/points${q}`)
      const body = await res.json().catch(() => ({}))
      if (!res.ok) {
        throw new Error(body.detail || `HTTP ${res.status}`)
      }
      if (orgIdRef.current !== _teamAtCall) return
      setTrashInspectId(graphId)
      setTrashInspect(body)
    } catch (e) {
      if (orgIdRef.current === _teamAtCall) {
        // A failed re-inspect (e.g. the graph was purged → 410) must not
        // leave a stale rescue panel open next to the error banner.
        if (trashInspectId === graphId) {
          setTrashInspectId(null)
          setTrashInspect(null)
        }
        setTrashMsg(e.message || 'Could not inspect graph — try again.')
      }
    } finally {
      setGraphBusy(false)
    }
  }

  async function loadMembers(orgId) {
    const tok = sessionTokenRef.current
    if (!tok || !orgId) return
    try {
      const res = await fetch(`${API_BASE}/v1/organizations/${orgId}/members`)
      // P3 (code-review): staleness guard — a newer team switch may have
      // landed while this request was in flight.
      if (orgIdRef.current !== orgId) return
      if (res.ok) {
        const data = await res.json()
        // Round-13: re-check after the parse — a switch landing between the
        // guard and the json resolution must not write the old team's members.
        if (orgIdRef.current !== orgId) return
        setMembers(data)
        setMembersStatus('ok')
      } else if (res.status === 403) {
        setMembers(null) // not owner/admin — cannot view
        setMembersStatus('denied')
      } else {
        setMembersStatus('error')
      }
    } catch {
      if (orgIdRef.current === orgId) setMembersStatus('error')
    }
  }

  async function inviteMember() {
    const _teamAtCall = currentOrgId // Round-16: mutation identity guard — a switch mid-flight must not act on the previous team
    if (busy) return // Round-27: in-function double-click guard (disabled attr is click-path only)
    if (!inviteEmail.includes('@')) return
    setBusy(true)
    setError('')
    try {
      const tok = sessionTokenRef.current
      if (!tok) throw new Error('No session')
      const res = await fetch(`${API_BASE}/v1/invites`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ org_id: currentOrgId, email: inviteEmail.trim(), role: inviteRole }),
      })
      if (!res.ok) {
        const b = await res.json().catch(() => ({}))
        if (res.status === 402) {
          // #1875: render the API's detail (upgrade vs at-capacity)
          // #4639: carry the structured 402 for the banner's nudge gate.
          // #5425: the server's string detail carries the contact route, but
          // THIS fallback did not — a non-string or absent detail (proxied /
          // empty body) left the customer at a tier ceiling with no way to talk
          // to us. The server's own copies of this sentence are routed, so this
          // one was the only silent copy (round 6).
          // #5208: a STRUCTURED detail ({"code", "message", …}) — a member cap
          // (`quota_exceeded`) vs a tier gate (`tier_required`) — must render
          // its own message and carry its code; falling through to the tier
          // copy below would tell a Builder-tier user at the seat cap to
          // upgrade to the tier they already hold.
          const d = b.detail
          setError({ message: typeof d === 'string'
            ? d
            : (d && typeof d.message === 'string' ? d.message
              : withLimitContact('Invites require the Builder or Team tier — upgrade to invite members.')),
          code: d && typeof d === 'object' && typeof d.code === 'string' ? d.code : undefined,
          status: res.status })
          setBusy(false)
          return
        }
        throw new Error(b.detail || `HTTP ${res.status}`)
      }
      setInviteEmail('')
      await loadMembers(currentOrgId)
      // Round-16: bail if the user switched teams mid-flight
      if (orgIdRef.current !== _teamAtCall) return

    } catch (e) {
      // Round-18: a stale request's error must not land under the new team
      if (orgIdRef.current === _teamAtCall) setError(e)
    } finally {
      setBusy(false)
    }
  }

  async function removeMember(userId) {
    const _teamAtCall = currentOrgId // Round-16: mutation identity guard — a switch mid-flight must not act on the previous team
    if (busy) return // Round-24/25: double-click guard BEFORE confirm (a second click must not re-pop the dialog)
    if (!confirm('Remove this member from the organization?')) return
    setBusy(true)
    setError('')
    try {
      const tok = sessionTokenRef.current
      if (!tok) throw new Error('No session')
      const res = await fetch(`${API_BASE}/v1/organizations/${currentOrgId}/members/${userId}`, {
        method: 'DELETE',
      })
      if (!res.ok) {
        const b = await res.json().catch(() => ({}))
        throw new Error(b.detail || `HTTP ${res.status}`)
      }
      await loadMembers(currentOrgId)
      // Round-16: bail if the user switched teams mid-flight
      if (orgIdRef.current !== _teamAtCall) return

    } catch (e) {
      // Round-19: stale DELETE error must not land under the new team
      if (orgIdRef.current === _teamAtCall) setError(e)
    } finally {
      setBusy(false)
    }
  }

  async function changeRole(userId, role) {
    const _teamAtCall = currentOrgId // Round-16: mutation identity guard — a switch mid-flight must not act on the previous team
    if (busy) return // Round-24: double-click guard
    setBusy(true)
    setError('')
    try {
      const tok = sessionTokenRef.current
      if (!tok) throw new Error('No session')
      const res = await fetch(`${API_BASE}/v1/organizations/${currentOrgId}/members/${userId}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ role }),
      })
      if (!res.ok) {
        const b = await res.json().catch(() => ({}))
        throw new Error(b.detail || `HTTP ${res.status}`)
      }
      await loadMembers(currentOrgId)
      // Round-16: bail if the user switched teams mid-flight
      if (orgIdRef.current !== _teamAtCall) return

    } catch (e) {
      // Round-19: stale PATCH error must not land under the new team
      if (orgIdRef.current === _teamAtCall) setError(e)
    } finally {
      setBusy(false)
    }
  }

  async function loadBackups(key) {
    const _teamAtCall = orgIdRef.current // Round-10: staleness guard
    // #2167 (rule 2): session-mode /v1/backups pins ?org_id=<selected> and
    // sends NO key header — the old shape team-scoped by the KEY header
    // (a zero-key session whose selected team ≠ first membership rendered
    // the first membership's backups: /v1/backups is ungated server-side, so
    // _session_user_org resolves memberships[0] without the param).
    // #1842 P1-2: /v1/backups is session-dual-auth (get_current_org_session_ungated).
    // Only the SESSION lane reaches this route: the BFF proxy requires the
    // `__Host-session` cookie, strips any client-built `authorization` header and
    // attaches its own Bearer, so key-mode (authMode 'apikey') cannot authenticate
    // here at all — it does not render the backups surface.
    // #4144: the `/v1/` prefix is REQUIRED, not cosmetic. `api()` targets the
    // same-origin BFF proxy, whose TypeScript route is `functions/api/v1/[[path]].ts`
    // and which rebuilds the upstream URL as `${API_ORIGIN}/v1/${rest}`. This call
    // predates the #3501/#4054 migration to the proxy and was the one call site left
    // without the prefix, so it asked `/api/backups` — a path with no Pages Function
    // — and the Backups card silently read as empty (404 in the console). Every other
    // call site in this file that reaches the HOSTED API goes through `/v1/…` (paths
    // like `/session` and `/profile` are Pages Functions and are served directly).
    // The route-side regression pin for this fix is tests/test_backups_v1_alias.py:
    // it reads the LIVE route table and requires every public backup route to have a
    // `/v1` alias. A file-wide guard over the dashboard's literal call paths is
    // proposed in #4446 (a runtime-derived check, not a static text scan).
    const q = _teamAtCall ? `?org_id=${encodeURIComponent(_teamAtCall)}` : ''
    try {
      const b = await api(`/v1/backups${q}`, { useSession: true })
      if (orgIdRef.current !== _teamAtCall) return // stale switch response
      const list = b.backups || []
      // #2784: retain the whole array — the Graphs tab derives a per-graph
      // "last backup" from it. Held INSIDE backupInfo so the team-switch and
      // logout wipes clear it with the rest of the state: a separate state
      // would leak the previous team's default row, whose bucket key is the
      // literal 'default' in every team. `count` semantics are untouched
      // (the API-Keys card still reads it).
      setBackupInfo(list.length
        ? { latest: list[0], count: list.length, backups: list }
        : { count: 0, backups: [] })
      setBackupsStatus('ok')
    } catch {
      // #1923: a transient 503/network failure is TERMINAL on a first load —
      // the Backups card flips to '—' immediately (no eternal skeleton) and the
      // Overview loaded announce still fires. Guard on the at-call team: a
      // stale failure from a previous team must not land under the new one.
      // #2784 review: but a FAILED REFRESH must not destroy a payload we
      // already hold — the Graphs-tab refetch can 503 after a good load, and
      // blanking here would flip the Last-backup column AND the untouched
      // API-Keys card to '—' on a blip. So the error transition only applies
      // when nothing successful is held (switchTeam/logout already wipe first,
      // so their '—' behaviour is unchanged).
      if (orgIdRef.current === _teamAtCall) {
        setBackupsStatus((s) => (s === 'ok' ? s : 'error'))
        setBackupInfo((prev) => (prev && prev.backups ? prev : null))
      }
    }
  }

  // Load team-scoped data whenever the active team changes. Members + graphs
  // are JWT team-scoped; the overview data (team/keys/sessions/backups) is
  // reloaded in switchTeam/completeLogin pinned to the selected team — every
  // read rides the session JWT + ?org_id= (#2246: no held key exists).
  React.useEffect(() => {
    if (currentOrgId) {
      orgIdRef.current = currentOrgId
      // #1893 (code-review P1): the mount-time refreshOnboarding() fired
      // BEFORE the team resolved (unpinned — server resolves memberships[0],
      // which is the WRONG team for a multi-membership user whose SELECTED
      // team is not the first membership). Re-fetch now that the team is
      // known, so onboarding (and the scope surface) track the selected
      // team. orgIdRef is set above, so the pinned GET targets the right
      // team. This also recovers a switch whose onboarding refetch failed
      // (the switchTeam catch swallowed it — the stale flag would otherwise
      // stay set and block hydration forever).
      refreshOnboarding().catch(() => {})
      loadMembers(currentOrgId)
      loadGraphs(currentOrgId)
      loadTrash(currentOrgId) // #2304 owner/admin trash section (no-op for members)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [currentOrgId])

  // #2728: the Configured-packs home's summary read. Keyed on the SELECTED
  // graph (a selector change refetches) and on the Settings tab (nothing else
  // renders a count), with the graph list supplying the initial default. The
  // first pass only CHOOSES a graph — the read happens on the next pass, so a
  // late-arriving /v1/graphs list cannot race a read of the wrong graph.
  //
  // A DELETED graph must not stay selected: `deleteGraphRow` refreshes `graphs`
  // but nothing clears the selection, so a stale id would be truthy, the
  // `defaultPacksGraphId` fallback would never be consulted, and the home
  // would re-read a 404 forever (with a Retry that can only re-issue it). The
  // non-empty guard keeps a graph list that has not loaded yet (or a transient
  // empty refresh) from clearing a valid selection.
  React.useEffect(() => {
    if (tab !== 'settings' || !currentOrgId) return
    const known = (graphs || []).filter((g) => g && g.graph_id).map((g) => g.graph_id)
    const selectedGone = !!packsHomeGraphId && known.length > 0
      && !known.includes(packsHomeGraphId)
    const gid = selectedGone ? null : (packsHomeGraphId || defaultPacksGraphId(graphs))
    if (gid !== packsHomeGraphId) {
      setPacksHomeGraphId(gid)
      if (selectedGone) {
        // Never leave the dead graph's count line (or its 404 copy) on screen
        // while the replacement read is in flight.
        setPacksHomeBody(null)
        setPacksHomeStatus(gid ? 'loading' : 'idle')
        setPacksHomeError(null)
      }
      return
    }
    if (!gid) return
    loadPacksSummary(gid)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tab, packsHomeGraphId, graphs, currentOrgId])

  // #1842 P2-3: the role=status cue must announce the loading→loaded
  // transition exactly ONCE — keying on `team` alone announced while the
  // per-card shimmers still ran, and keying on the tab re-announced on every
  // switch back to Overview. Gate on data-completeness: the real card frame
  // is up (team) and every card source reached a terminal/loaded state.
  // #1842 P2 (re-review): a REF latch never schedules a render, so the cue
  // text stayed 'Loading overview…' forever unless another re-render
  // happened — STATE, not a ref, so the announce fires via a real update.
  // #1842 P2 (final review): graphs counts as done on ANY terminal state —
  // 'error'/'denied' included — so a failed /v1/graphs still announces
  // "Overview loaded" instead of reading "Loading overview…" forever while
  // the Graphs card shows terminal '—' (mirrors members/backups terminal
  // handling).
  // #1923: backups counts as complete on ANY terminal state — 'error' included —
  // so a failed /backups still announces "Overview loaded" instead of reading
  // "Loading overview…" forever while the Backups card shows terminal '—'
  // (mirrors graphsStatus/membersStatus terminal handling).
  const overviewDataComplete = !!team && graphsStatus !== 'loading' && membersStatus !== 'loading' && backupsStatus !== 'loading'
  const [overviewAnnounced, setOverviewAnnounced] = React.useState(false)
  React.useEffect(() => {
    if (!overviewAnnounced && overviewDataComplete) setOverviewAnnounced(true)
  }, [overviewDataComplete, overviewAnnounced])
  const tabStatusText = tab === 'overview'
    ? (overviewAnnounced ? 'Overview loaded' : 'Loading overview…')
    : ({
        map: 'Map loaded',
        keys: 'API Keys loaded',
        graphs: 'Graphs loaded',
        members: 'Members loaded',
        billing: 'Billing loaded',
        settings: 'Settings loaded',
        profile: 'Profile loaded',
      }[tab] || `${tab} loaded`)

  // #1842 P1 (re-review, b): eternal-skeleton floor — if ANY overview
  // skeleton has been showing for > STALE_LOADING_MS (e.g. loadTeams
  // silently no-oped on !tok or a fetch failure, so currentOrgId never
  // pinned and loadMembers/loadGraphs/loadBackups never ran), the card
  // render flips the shimmer to '—' instead of spinning forever.
  // frameStartRef records when the skeleton window began; a 1s interval
  // ticks `now` ONLY while a skeleton is live on the Overview tab (team
  // null, or any card source still loading), then clears itself. The clock
  // resets when the window resolves (a completed frame sets a fresh start
  // for the next skeleton window, e.g. a later team switch).
  const STALE_LOADING_MS = 15000
  const frameStartRef = React.useRef(null)
  const [now, setNow] = React.useState(() => Date.now())
  // #1858 (P3): staleFired LATCHES the floor. frameStale below is derived
  // from the clock (ref + now), so once the tick effect nulls frameStartRef
  // at firing time a later unrelated setState recomputes frameStale=false
  // and resurrects the shimmer for another 15s. STATE, not a ref: the load-
  // site clears (switchTeam / revert / logout) must force a recompute render
  // so the tick effect re-runs and stamps a fresh floor — a ref write
  // schedules no render, so a switch that happened to change no other state
  // would leave the '—' frame up with no clock behind it. (The effect-time
  // set/clear happens to coincide with an already-scheduled render — the
  // clock fire or the data landing — so those two writes add no render.)
  // The latch is per-load: cleared on window resolve, on team→null, and at
  // the three load-initiation sites (covers null→null from the terminal
  // '—' state where the reset effect's team dep doesn't fire).
  const [staleFired, setStaleFired] = React.useState(false)
  // #1842 P2-1 (final review): the clock must NOT run (or stamp frameStart)
  // while the first-timer sits on the welcome screen — the Overview section
  // can't render there, so ticking would re-render the whole app for nothing,
  // AND a lingering welcome (> STALE_LOADING_MS) would open the dashboard
  // with an already-stale frame (instant '—' instead of shimmer for a fast
  // load). Gate overviewSkeletonLive on !welcomeMode; the tick effect's else
  // branch keeps frameStart null while welcome is up.
  // #1858 (review A): also gate on authed — the checking/claim screens
  // render via the early return at !authed, so the Overview skeleton is
  // never visible pre-login. Without the gate, a slow session restore
  // (> STALE_LOADING_MS under the checking screen) would fire the floor and
  // latch staleFired while NO skeleton was ever on screen, then open the
  // dashboard on '—' for a load that just started.
  const overviewSkeletonLive = authed && tab === 'overview' && !welcomeMode &&
    (team === null || graphsStatus === 'loading' || membersStatus === 'loading' || backupsStatus === 'loading')
  // clockStale: raw 15s check against the frame start. frameStale: what the
  // render reads — latched once the floor has ever fired for this load.
  const clockStale = frameStartRef.current !== null && (now - frameStartRef.current) > STALE_LOADING_MS
  const frameStale = staleFired || clockStale
  // #1842 P2-1: reset the frame start when the Overview section actually
  // mounts (team null + Overview tab + not welcome) so no stale stamp carries
  // over from the welcome screen. #1858: every team→null transition here is a
  // genuine new load (switchTeam, its revert path, logout) — clear the stale
  // latch too, or the next team's skeleton would open on '—'. (The window is
  // PER-WINDOW: tab/welcome changes also clear the latch via the tick's
  // !overviewSkeletonLive branch, so leaving Overview and returning re-arms
  // a fresh 15s floor for the same stuck load — pre-fix behavior, accepted.)
  // Declared BEFORE the tick effect so a fresh stamp in the same commit is
  // never clobbered.
  React.useEffect(() => {
    if (tab === 'overview' && !welcomeMode && team === null) {
      frameStartRef.current = null
      setStaleFired(false)
    }
  }, [tab, welcomeMode, team])
  // #1842 P2-2 (final review): gate the tick on !frameStale too — once the
  // skeleton flips to the terminal '—' the clock must terminate (clear the
  // interval), not re-render the app every second forever.
  // #1858 (P2): re-stamp INSIDE the interval callback. The reset effect
  // (deps [tab, welcomeMode, team]) nulls frameStartRef on a mid-load team
  // switch, but neither overviewSkeletonLive nor frameStale change, so this
  // effect never re-runs — without the in-callback re-stamp the old interval
  // would tick with a null ref and frameStale could never become true. The
  // re-stamp fires only when the ref IS null (ref non-null ⟹ the window
  // continues from its original stamp — e.g. a null→null switch mid-load
  // keeps the pre-switch deadline, which is correct: the shimmer has been
  // showing since the load began).
  React.useEffect(() => {
    if (overviewSkeletonLive && !frameStale) {
      if (frameStartRef.current === null) frameStartRef.current = Date.now()
      const id = window.setInterval(() => {
        if (frameStartRef.current === null) frameStartRef.current = Date.now()
        setNow(Date.now())
      }, 1000)
      return () => window.clearInterval(id)
    }
    frameStartRef.current = null
    // #1858 (P3): latch the floor on the raw clock firing, but ONLY while the
    // skeleton window is still live; clear the latch when the window resolves
    // (data landed, tab/welcome changed) so a resolved window never leaves a
    // latch that blocks a legitimate later skeleton.
    if (overviewSkeletonLive && clockStale) setStaleFired(true)
    else if (!overviewSkeletonLive) setStaleFired(false)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [overviewSkeletonLive, frameStale])

  // #4330: createKey REPORTS its outcome — it returns the minted plaintext on
  // success and null on every failure (busy re-entry, invalid Custom date, the
  // identity guard, a rejected mint, a 2xx with no plaintext). Callers gate the
  // form → 'done' transition on that return value. Before this, every caller
  // advanced unconditionally, so a failed mint left `newKey` at its initial
  // null: the reveal rendered an empty `.key-value` box and "Copy & done" ran
  // `navigator.clipboard.writeText(null)` → the four-character string "null".
  async function createKey() {
    // Round-17 (P3): capture the team AT CALL TIME — the previous guard compared
    // orgIdRef.current to currentOrgId, which are always written together and
    // can never diverge, so it was dead code. Capture to a local and compare
    // against the ref after the await (the round-16 mutation pattern).
    const _teamAtCall = currentOrgId
    if (busy) return null // Round-27: in-function double-click guard (disabled attr is click-path only)
    // #2426: a Custom-date preset with no valid in-range date must not mint
    // — the button is also disabled, but Enter-to-create needs the same gate
    // (never silently mint a Never key when the user picked Custom).
    if (newKeyExpiryPreset === 'custom' && !expiryDaysFromDate(newKeyExpiryDate)) return null
    setCapNotice('')
    setKeyModalCapNotice('')
    setError('')
    setBusy(true)
    try {
      // #2246 (ADR-010): mintKey rides the session JWT (rule 4) + pins
      // ?org_id= — no held key is involved in session-mode create.
      // #2426: preset → expires_in days (Never → null → no param).
      const days = newKeyExpiryPreset === 'never' ? null
        : (newKeyExpiryPreset === 'custom' ? expiryDaysFromDate(newKeyExpiryDate)
          : Number(newKeyExpiryPreset))
      const matrixPayload = apiKeyPayloadFromMatrix(newKeyMatrix, graphs)
      if (matrixPayload && matrixPayload.__invalid) {
        setError(matrixPayload.__invalid)
        return null
      }
      const mk = await mintKey('', newKeyName.trim() || undefined, days, newKeyWritesTo, newKeyReadsMode, newKeyReadGraphIds, matrixPayload)
      // Identity guard BEFORE any UI write: a team switch during the POST must
      // not render this team's plaintext key card or key table under the new
      // team's header (switchTeam's setNewKey(null) already ran for the new team).
      if (orgIdRef.current !== _teamAtCall) return null
      // #4330/#4359: a 2xx that carries no REVEALABLE plaintext is NOT a
      // reveal. The secret is unrecoverable at this point, so refuse the
      // success path rather than render an empty box (and never let a
      // non-string/blank value reach the clipboard or claim "Copied ✓"). The
      // shared predicate — not a bare falsy check — also catches the
      // truthy-but-unrevealable shapes (`42`, `{}`, `[]`, `'   '`), which are
      // non-falsy and used to latch a blank/uncopyable reveal with no error.
      const plaintext = revealableMintPlaintext(mk)
      if (!plaintext) {
        // Refresh FIRST, then surface the refusal: `loadAll` owns the same
        // `error` slot and overwrites it from its own catch, so the message
        // that a live key exists and must be revoked would otherwise be lost to
        // a generic network error. The identity guard is re-applied: a switch
        // during the refresh must not carry this team's message under the new
        // team's header.
        await loadAll('')
        if (orgIdRef.current !== _teamAtCall) return null
        setError(revealRefusalFor('new key\u2019s value') + ' Refresh the list and revoke any unlabeled key you just created.')
        return null
      }
      setNewKey(plaintext)
      setKeyCopied(false)
      setKeyCopyFailed(false)
      // #2426: the show-once card states the key's expiry — the authoritative
      // server echo (absent on a Never mint → null → 'never expires').
      setNewKeyExpiresAt((mk && mk.expires_at) || null)
      setNewKeyName('')
      setNewKeyExpiryDate('')
      await loadAll('')
      return plaintext
    } catch (e) {
      // Round-18: a stale request's error must not land under the new team
      if (orgIdRef.current === _teamAtCall) {
        // #1147: a tier-cap 402 (hosted_api._check_team_limit) is a LIMIT,
        // not an error — surface the upgrade prompt with the real cap. The
        // dialog carries the same message in its OWN slot (#4330) so the user
        // learns the reason without dismissing it; the tab banner still shows
        // after a dismiss.
        if (e.status === 402) {
          const notice = upgradeNoticeFrom(e.message, team, teamHasUpgrade(team))
          setCapNotice(notice)
          setKeyModalCapNotice(notice)
          setError('')
        } else {
          setError(e)
        }
      }
      return null
    } finally {
      setBusy(false)
    }
  }

  // #4330: the reveal's Copy is its OWN control (never fused with dismiss — a
  // failed copy used to take the shown-once key with it). It never writes a
  // non-string: `navigator.clipboard.writeText(null)` stringifies to "null".
  async function copyNewKey() {
    // #4359: the SAME predicate the reveal gate uses. A whitespace-only
    // `newKey` must not be written to the clipboard — `writeText('   ')`
    // resolves and the handler then set `keyCopied = true`, a false
    // "Copied ✓" over a clipboard that holds only whitespace.
    const plaintext = revealablePlaintext(newKey)
    if (!plaintext) return
    // Feed the connect snippet even if the clipboard refuses (in-memory only).
    setWizardDurableKey(plaintext)
    try {
      await navigator.clipboard.writeText(plaintext)
      setKeyCopied(true)
      setKeyCopyFailed(false)
    } catch {
      // #2735/#2392 class: keep the shown-once plaintext on screen and select
      // it for a manual copy rather than losing it to a failed clipboard write.
      setKeyCopied(false)
      setKeyCopyFailed(true)
      const el = document.querySelector('.key-create-modal .key-value')
      if (el) {
        const range = document.createRange()
        range.selectNodeContents(el)
        const sel = window.getSelection()
        sel.removeAllRanges()
        sel.addRange(range)
      }
    }
  }

  // #4330: the create-key reveal's key. Derived ONCE here so the render is
  // total: the done stage shows iff this is a non-empty string, and the form
  // renders in every other state — so a falsy `newKey` can never produce the
  // empty `.key-value` box (the owner's "square") and is never handed to
  // `navigator.clipboard.writeText` (which stringifies `null` to "null").
  // #4359: the SAME shared predicate as the latch and the copy — a truthy
  // non-string or a whitespace-only `newKey` no longer renders a blank reveal;
  // the form is its exact-complement else-branch, so it stays the single gate.
  const newKeyReveal = (keyModalStage === 'done' && revealablePlaintext(newKey)) || ''

  // #4342/#4359/#4370: the reveal predicate is no longer declared here — it is
  // `revealablePlaintext`/`revealableMintPlaintext` from `./sessionKey.js`
  // (module scope, so the pure connect module reads the SAME guard). Every
  // reveal/embed writer in this file reads them before it stores; see
  // sessionKey.js for the blankness class they cover.

  // #4370 (D2): ONE refusal contract for every reveal seam. The seams' REMEDIES
  // legitimately differ (create vs rotate-already-revoked vs labeled connect
  // mint vs the create-graph envelope), so only the prefix — the part that
  // tells the user the value exists but cannot be shown — is shared; each seam
  // appends its own remedy sentence. Before this, `mintGraphKey` was the one
  // seam with divergent wording (`Mint response did not include a key`), so the
  // "cannot be shown" contract could not be asserted across the whole set.
  function revealRefusalFor(subject) {
    return `The server did not return the ${subject}, so it cannot be shown.`
  }

  // #4429: the rotate outcome OF THE ACTIVE TEAM — the ONE reader that scopes
  // the retained per-team outcomes to the team that owns them. Every consumer
  // of a rotate outcome goes through here (the reveal, its expiry, the
  // partial-state notice) and nothing else reads `rotateOutcomes`, so a switch
  // can retain an outcome without any surface ever rendering it under the
  // wrong team's header.
  function rotateOutcomeFor(outcomes, orgId) {
    if (!outcomes || !orgId) return null
    return outcomes[orgId] || null
  }

  // #8255: the ONE clearer for a retained ambiguous-failure notice — used by the
  // two RESOLUTION hooks in `regenerateKey` (the same-team path that has just
  // produced the richer row-truth message, and the definite-4xx branch that just
  // completed the fresh read the notice asks for). It only clears THAT team's
  // `ambiguous` field: the record is also the reveal's home and the
  // partial-state notice's, and another team's record is not ours to touch.
  // Returning `prev` unchanged when there is nothing to clear is a React
  // bail-out — no re-render, no state write.
  //
  // #8255 (review P2): the clear is ROW-SCOPED and must name the key it is
  // clearing. The notice is row-scoped copy (`… refresh the key list before
  // relying on <row>`) and it is the only record that a destructive call has an
  // UNKNOWN outcome, so dropping it for a different row — or for an attempt that
  // resolved nothing — silently retires a disclosure nothing re-establishes.
  // `ambiguousKeyId` is written by the latch beside `ambiguous`, so a caller that
  // names a different key (or names none) leaves the record untouched, which is
  // the fail-conservative direction: a true notice retained is a nuisance, a
  // true notice dropped is the defect this whole disclosure exists to close.
  function clearRotateAmbiguity(orgId, keyId) {
    setRotateOutcomes((prev) => {
      const cur = prev && prev[orgId]
      if (!cur || !cur.ambiguous) return prev
      if (!keyId || cur.ambiguousKeyId !== keyId) return prev
      return { ...prev, [orgId]: { ...cur, ambiguous: '', ambiguousKeyId: '' } }
    })
  }

  const rotateOutcome = rotateOutcomeFor(rotateOutcomes, currentOrgId)

  // #4342: the rotate replacement's key, derived ONCE for the same reason as
  // `newKeyReveal` above — the reveal renders iff this is a non-empty string,
  // so a falsy `rotateOutcome.plaintext` can never produce the empty
  // `.key-value` box and is never handed to `navigator.clipboard.writeText`.
  // `regenerateKey` already refuses to latch a plaintext-less mint (the old key
  // is revoked by then); this is the render-side half of that same guard.
  const rotatedKeyReveal = (rotateOutcome && revealablePlaintext(rotateOutcome.plaintext)) || ''

  // #4355/#4429: the partial-state disclosure, from the same team-scoped
  // record — reading it through `rotateOutcome` is what keeps a retained
  // warning from surfacing on a team whose keys it does not describe.
  const rotateNoticeText = (rotateOutcome && rotateOutcome.warning) || ''

  // #8249: the plaintext-less refusal of the ACTIVE team — the third
  // disclosure on the same record, and the one that had no retained home. The
  // block that produced it sat after the team-identity guard and wrote to the
  // transient `error` slot, so a switch across the rotate RTT dropped the only
  // notice that the rotate had destroyed a key. Reading it through the same
  // team-scoped reader keeps a retained refusal off a team whose rows it does
  // not describe.
  const rotateRefusalText = (rotateOutcome && rotateOutcome.refusal) || ''

  // #8255: the FOURTH disclosure on the same record — the ambiguous-failure
  // notice ("the rotate request failed and its outcome could not be confirmed").
  // It exists because `regenerateKey`'s catch used to return at the team
  // identity guard before it could say anything at all, so a switch across the
  // rotate RTT left the user with no notice that a destructive one-shot call had
  // an unknown outcome. The notice is latched on the team that owns the row and
  // read through the same team-scoped reader as its three siblings, so it can
  // never surface under a header whose rows it does not describe.
  const rotateAmbiguousText = (rotateOutcome && rotateOutcome.ambiguous) || ''

  // #8249 (review P2): the error banner's ONE composed message. The retained
  // refusal OUTRANKS the transient `error` slot: the plaintext-less path
  // latches the refusal and then runs `await loadAll('')`, which writes its OWN
  // failure into that slot — so without this precedence a compound failure
  // (the rotate succeeded, the follow-up read did not) would render
  // `Failed to fetch` and hide the one message that says the old key was
  // revoked. That displacement is exactly what the pre-#8249 ordering avoided
  // by writing the refusal last; latching it on the record moved the write, so
  // the precedence has to live here. An empty refusal leaves the `error` slot
  // authoritative (and an empty error leaves the refusal to render alone).
  //
  // #4721 (review P2): "outranks" may not mean "discards". A NEWER definite
  // 4xx detail arrives in the transient slot while a refusal can still be
  // latched from an earlier rotate for the same team — and the #8249 refusal's
  // own remedy text invites exactly that next request ("Refresh the list,
  // revoke the unused replacement row, and create a new key" — retrying the
  // rotate against the dead row answers the non-occupying 409). Dropping that
  // detail made the branch's whole promise ("the server's precise detail is
  // the disclosure") false whenever a refusal was latched. Both are true and
  // answer different questions, so both render: the retained destruction
  // record FIRST (never dropped, the #8249 precedence), the fresh detail after
  // it. An empty side keeps the other authoritative, as before.
  //
  // #8255: the ambiguous-failure notice is the second RETAINED disclosure and
  // takes the same precedence class as the refusal — both are records the
  // transient, un-keyed `error` slot cannot hold (they must outlive a switch),
  // and both render ahead of a fresh transient detail rather than replacing it.
  // They are NOT mutually exclusive, and this function deliberately does not
  // assume it: the latch MERGES into the record, so a plaintext-less rotate's
  // `refusal` and a later ambiguous failure's `ambiguous` can sit on the same
  // team's record at once (and a switch across the second attempt then retains
  // both). Coexisting is honest — the two answers are about different rows and
  // each names its own — so they are composed rather than one being suppressed.
  //
  // #8255 (review P2): the supersede rule is ROW-scoped on BOTH sides — the
  // notice may only be dropped when something resolved THAT row's ambiguity, and
  // (symmetrically) the latch below will not overwrite a retained notice that
  // names a different, still-unresolved row. Reading a rule that is enforced in
  // one direction only is how the other direction got re-opened.
  function errorBannerText(error, refusalText, ambiguousText) {
    const transient = errorMessage(error)
    const retained = [refusalText, ambiguousText].filter(Boolean).join(' ')
    if (retained && transient) return `${retained} ${transient}`
    return retained || transient
  }

  // #4370: the GRAPH reveal's key (the create-graph envelope + the per-graph
  // mint), derived ONCE for the same reason as `newKeyReveal` /
  // `rotatedKeyReveal`. Its two writers now latch through the shared predicate,
  // and this is the render-side half of the same guard: the modal mounts iff
  // this is a non-empty, non-blank string, so no future writer can mount it
  // with a value the user cannot copy or with a blank `.key-value` (the #4330
  // "square"), and the raw `revealKey.plaintext` is never handed to
  // `navigator.clipboard.writeText`.
  const revealKeyReveal = (revealKey && revealablePlaintext(revealKey.plaintext)) || ''

  // #4370: the graph reveal's Copy. Reading the DERIVED gate — not the raw
  // state — means the clipboard always receives exactly the value the user can
  // see, and a falsy read returns before the clipboard is touched (`writeText`
  // stringifies a non-string: `String(null)` is the four-character "null").
  // The #2735 class is preserved: the reveal is dismissed only once the write
  // has resolved, so a refused clipboard cannot destroy the only copy.
  async function copyRevealKey() {
    const plaintext = revealKeyReveal
    if (!plaintext) return
    try {
      await navigator.clipboard.writeText(plaintext)
      closeRevealKey()
    } catch {
      // Keep the shown-once key on screen and select it for a manual copy
      // (mirrors copyNewKey / copyRotatedKey).
      const el = document.querySelector('.modal .key-value')
      if (el) {
        const range = document.createRange()
        range.selectNodeContents(el)
        const sel = window.getSelection()
        sel.removeAllRanges()
        sel.addRange(range)
      }
    }
  }

  // #4330: Done dismisses the reveal — the key is already live and listed; this
  // only drops the browser's last copy of the plaintext. Guarded so a click
  // cannot silently destroy a shown-once secret the user never copied. The
  // backdrop routes through here too (review P2: an unguarded backdrop was the
  // reveal's most common dismiss path, and it bypassed this guard).
  //
  // Review cycle 4 (P2): the prompt deliberately claims only what is TRUE —
  // this DIALOG will not show the key again. It must not claim the key is
  // unrecoverable: this same function hands the plaintext to `wizardDurableKey`,
  // which the connect step renders, so an unrecoverability claim would be false
  // (the repo pins exactly this standard — `KEY_VISIBILITY_NOTE` and the
  // wizardConnectTripwire "shown once" ban).
  function dismissKeyModal() {
    // #4359: the same predicate — a blank `newKey` is not a secret worth a
    // confirm, and must not be fed to the connect step's `wizardDurableKey`.
    const plaintext = revealablePlaintext(newKey)
    if (plaintext && !keyCopied
        && !window.confirm('Close without copying it? This dialog will not show the key again.')) return
    if (plaintext) setWizardDurableKey(plaintext)
    setKeyModalOpen(false)
    // #8670: release the inert background BEFORE the restore — an element inside
    // an inert subtree is not focusable, so a restore that ran first would
    // silently no-op (#2577). Both are one-shot, so the effect cleanup is safe.
    if (keyModalInertRef.current) keyModalInertRef.current()
    restoreFocus(keyModalRestoreRef)
    setNewKey(null)
    setNewKeyExpiresAt(null)
    setKeyCopied(false)
    setKeyCopyFailed(false)
    setKeyModalCapNotice('')
  }

  async function regenerateKey(keyId) {
    // #4355: rotate is ONE server call — `POST /v1/team/keys/{id}/rotate`.
    //
    // Why the two-call shape is gone. It used to `mintKey()` then
    // `revokeKey(keyId, {skipConfirm:true})` — both against the SAME capped
    // `POST /v1/team/keys` / `DELETE` pair. The mint leg therefore ran while
    // the old row still held its slot, so a team AT `max_api_keys` had its
    // replacement refused 402 and the rotate simply failed — the issue this
    // endpoint closes. The single call is CAP-NEUTRAL BY CONSTRUCTION: the
    // replacement consumes the slot the displaced row releases (the server
    // proves the old row is one the count actually charged, then admits the
    // mint against the post-release count). `POST /v1/team/keys` itself is
    // unchanged and still 402s at the cap — rotate is not an exemption.
    //
    // The server owns the ordering that used to live here (create first, then
    // revoke), so the client no longer has a window between the two legs. What
    // it keeps is the stale-response rule below: a team switch during the RTT
    // must not land this team's reveal (or its warning) under the new team's
    // header. #4429: the guard scopes what renders, it no longer DISCARDS the
    // outcome — the latch sits before it, keyed by the owning team. The
    // replacement is still never installed into the browser (no
    // localStorage/teamKeysRef/apiKey write) — it is delivered once through
    // `rotateOutcomes`, and the old key is revoked by the same call (#2246).
    if (busy) return
    const row0 = (keys || []).find((k) => (k.id || k.key_id) === keyId)
    const rowName = (row0 && row0.name) || 'this API key'
    // #2246 (PM-1): the confirm names the row (name · prefix · created) so a
    // one-click rotate never silently kills an agent key the user cannot
    // identify (rows are hash-only; names may be unset).
    // #2426: the confirm ALSO states the replacement's expiry — the old
    // key's lifetime span is re-applied from mint-time with a fresh clock
    // (Cloudflare 'resets relative to now' semantics); Never stays Never.
    // The span still rides the body as `expires_in`; a null span sends no
    // expiry at all, and the SERVER then inherits the displaced row's exact
    // `expires_at` (never widening an expiring key to a Never one).
    const rowLifetime = lifetimeDaysFromRow(row0)
    const replacementExpiry = rowLifetime
      ? `The replacement expires ${fmtExpiryDate(new Date(Date.now() + rowLifetime * _MS_PER_DAY).toISOString())} (the same ${rowLifetime}-day lifetime as this key).`
      : 'The replacement never expires (same as this key).'
    if (!confirm(`Rotate ${keyRowDisclosure(row0, 'this API key')}? A replacement key is created (shown once) and ${rowName} is revoked — applications using the old key will stop working. ${replacementExpiry}`)) return
    setCapNotice('')
    setError('')
    setBusy(true)
    // Round-20 (P2)/#4355: capture the team at call — the request is a mutate
    // that revokes a row, and a mid-flight switch must neither land this
    // team's reveal/warning under the new team's header nor publish its error
    // there. Declared OUTSIDE the try so the catch's stale-response guard
    // reads the same value.
    const _teamAtCall = currentOrgId
    // #8255 (review P2): there is deliberately NO clear here. An earlier version
    // cleared the team's retained ambiguity at attempt start, on the rationale
    // that "the notice's remedy is exactly what this attempt performs" — but at
    // attempt start NOTHING is known yet, and two outcomes of this attempt
    // resolve nothing (a 402 sets the cap notice and performs no refresh; a
    // definite 4xx that loses the team at its identity guard returns before the
    // refresh too), so the disclosure was discarded and never re-established.
    // The clear now lives at the two points that actually RESOLVE a notice: the
    // same-team row-truth message below, and the definite-4xx branch AFTER its
    // refresh has landed.
    try {
      // #2229/#4355: label carry-over — the row may leave the closure list
      // mid-flight (switch/refresh) — degrade to an unlabeled rotate. The
      // expiry re-application (#2426) rides the SAME body.
      const oldRow = (keys || []).find((k) => (k.id || k.key_id) === keyId)
      // #2230/#2167 rule 4: pin the SELECTED team — without it the server
      // resolves the session team from memberships[0] and a multi-membership
      // owner rotates against the wrong team's key set (mirrors the revoke
      // DELETE + the toggle/rename PATCH pins).
      const q = (sessionTokenRef.current && _teamAtCall) ? `?org_id=${encodeURIComponent(_teamAtCall)}` : ''
      const rbody = {}
      const carryName = (oldRow && oldRow.name) || undefined
      if (carryName) rbody.name = carryName
      const carryDays = lifetimeDaysFromRow(oldRow)
      if (carryDays != null && !Number.isNaN(carryDays)) rbody.expires_in = carryDays
      const mk = await api(`/v1/team/keys/${keyId}/rotate${q}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        useSession: true,
        body: JSON.stringify(rbody),
      })
      // #4429: the single call has already minted the replacement AND revoked
      // the displaced row, so THIS response is the only delivery of the
      // replacement's plaintext (hash-only server-side — "shown once"). The
      // outcome is therefore latched BEFORE the team-identity guard, tagged
      // with the team that owns it: a switch across this RTT must never discard
      // a secret the server can no longer hand out again. Retention is safe
      // because the derive block's `rotateOutcomeFor` is the only reader — a
      // retained outcome renders on its own team's surface and nowhere else.
      //
      // The identity guard below still governs every CROSS-TEAM write: the
      // refusal names THIS team's row, the prefix clear reads THIS team's held
      // plaintexts, and `loadAll` refreshes THIS team's key list — none of
      // those may land on the new team.
      const plaintext = revealableMintPlaintext(mk)
      if (plaintext) {
        // #4355: the server states whether the displaced row was actually
        // revoked. When the destructive leg could not be completed AND its
        // rollback also failed, BOTH keys are live — the server still returns
        // the live replacement's plaintext (the only alternative is losing a
        // live secret) and a warning. It rides the outcome so a switch cannot
        // drop it, and it is disclosed on the owning team's surface only.
        const warning = (mk && mk.warning) ? String(mk.warning) : ''
        // Functional update: a latch for ANOTHER team must not wipe an outcome
        // retained for a third one, and a concurrent rotate on this team must
        // not lose this latch to a stale closure.
        setRotateOutcomes((prev) => ({
          ...prev,
          [_teamAtCall]: { plaintext, expiresAt: (mk && mk.expires_at) || null, warning },
        }))
      } else {
        // #8249: the third outcome — a 2xx carrying NO revealable plaintext.
        // The secret is unrecoverable by now, so there is no secret to retain;
        // what must be retained is the DISCLOSURE. It is latched with the team
        // whose row it names, BEFORE the identity guard below, for the same
        // reason the plaintext is (#4429): the guard scopes WHERE an outcome
        // renders, it must not decide WHETHER the user is told. A switch
        // across the RTT used to stop this branch before it ran, so the user
        // learned about the destroyed key only by noticing a revoked row and
        // an unexplained extra one.
        //
        // `refusal` is its own field: the `warning` beside it is a partial
        // state (both keys live), not a lost secret, and one field for both
        // would muddle the two disclosures (#4355/#8249). The server contract
        // says a `replaced_revoked:false` response also carries the live
        // replacement's plaintext, but this branch keeps the warning rather
        // than dropping it — a response that carried both is still one the
        // user has to act on, and this disclosure is the one that had no
        // retained home.
        //
        // #8249 (review P1): this record is ALSO the reveal's one home, and a
        // plaintext-less rotate DELIVERS no secret. Writing `plaintext: ''`
        // here would destroy a live, unread replacement minted by an EARLIER
        // successful rotate on this same team — the server is hash-only and
        // can never re-deliver it ("shown once"), so that overwrite is pure
        // data loss. Carry the prior reveal (plaintext + expiry) and any prior
        // partial-state warning forward; only the refusal half is new. The
        // remedy string routes through the shared `revealRefusalFor` contract
        // (#4370) rather than hardcoding the prefix.
        setRotateOutcomes((prev) => {
          const prior = prev[_teamAtCall] || {}
          return {
            ...prev,
            [_teamAtCall]: {
              plaintext: prior.plaintext || '',
              expiresAt: prior.expiresAt || null,
              warning: (mk && mk.warning) ? String(mk.warning) : (prior.warning || ''),
              refusal: revealRefusalFor('replacement key\u2019s value') + ` ${rowName} has already been revoked, so applications using the old key have stopped working. Refresh the list, revoke the unused replacement row, and create a new key.`,
            },
          }
        })
      }
      // A stale response may not write anything that renders under the new
      // team's header (the prefix clear and the refresh below). The refusal is
      // no longer in that list (#8249) — it is latched above, keyed by the
      // team it names, so a switch retains it instead of dropping it.
      if (orgIdRef.current !== _teamAtCall) return
      // #4342: a 2xx rotate that carries no revealable plaintext is NOT a
      // reveal. The secret is unrecoverable at this point AND the old key was
      // revoked by the call above, so the only honest outcome is to say so —
      // never to latch a falsy (or non-string, or blank) plaintext, which
      // rendered an empty `.key-value` box whose copy wrote the empty string
      // (the #4330 class on the rotate surface; `mintGraphKey` and `createKey`
      // already refuse the falsy case). The remedy is rotate-specific: create
      // cannot lose a live credential, rotate already has.
      if (!plaintext) {
        // #8249: the refusal is NOT written to the `error` slot any more. That
        // slot is not team-keyed and `loadAll` overwrites it from its own
        // catch — so it could not hold a disclosure that has to outlive a
        // switch, and the identity guard above used to drop the write
        // entirely (the compound failure the old ordering worked around: the
        // rotate succeeded, so the message is the only thing that tells the
        // user their old key is gone). The record latched above is the one
        // home; the banner reads it through `rotateOutcomeFor`, i.e. the
        // active team's record only.
        //
        // The refresh still belongs here: the replacement row exists
        // server-side and the displaced row is revoked, so the table has to
        // show both. It runs only when the team is still ours — a stale
        // response must not refresh another team's list.
        await loadAll('')
        return
      }
      // #2246 (review, P2)/#4355: the SAME row-truth prefix clear `revokeKey`
      // performs. The server revoked the displaced row inside this call, so an
      // in-memory welcome/connect plaintext belonging to THAT row must not
      // outlive it — otherwise the overview "live" claim and the connect
      // snippet keep embedding a credential this rotate just killed. (The
      // rotate replacement itself is delivered once through `rotateOutcomes`
      // above and is never installed into the browser, so nothing else needs
      // clearing.)
      if (row0 && row0.key_prefix) {
        if (welcomeKey && welcomeKey.startsWith(row0.key_prefix)) setWelcomeKey('')
        if (wizardDurableKey && wizardDurableKey.startsWith(row0.key_prefix)) setWizardDurableKey('')
      }
      // #2246: no held install — the replacement is shown once and managed
      // from the table like any other durable. #2735: its OWN outcome state
      // (`rotateOutcomes`), never the create modal's newKey — the create
      // modal's dismiss paths clear newKey, which would destroy this unread
      // replacement (the old key is already revoked by this point). #4429:
      // latched above, BEFORE the identity guard — see the comment there.
      await loadAll('')
    } catch (e) {
      // #8255: the AMBIGUOUS-failure disclosure is latched BEFORE the identity
      // guard, on the team that owns the row — the #8249 pattern applied to this
      // branch. #8249 fixed the plaintext-less 2xx; the guard's OTHER casualty is
      // here, where it was the catch's first statement: a switch across the
      // rotate RTT returned before the re-read, so the client never learned
      // whether the destructive one-shot rotate completed and the user was told
      // nothing. `POST /v1/team/keys/{id}/rotate` revokes the displaced row and
      // delivers the replacement's secret once, so a dropped or timed-out reply
      // is exactly the #4355 "lost response" state this branch exists to
      // disclose (the #4355/#4429/#4342/#4356 rotate family).
      //
      // The guard keeps its job for everything else — it scopes every CROSS-TEAM
      // write (the cap notice, the server's 4xx detail, the refresh ordering,
      // the row-truth re-read) — but it may not decide WHETHER the user is told:
      // the same guard that scoped where an outcome renders was never allowed to
      // suppress the outcome (#8249's ruling, applied here).
      //
      // The content is the WEAKER honest form, deliberately. No row truth has
      // been read at latch time, and after a switch it can no longer be read for
      // this team at all: `loadAll` pins `orgIdRef.current` at ITS call time, so
      // calling it after the switch would refresh the NEW team's key list. The
      // stronger "now shows as revoked … a replacement key exists" claim is
      // therefore unreachable here, and a notice that made it would be a lie in
      // the page (the #4721 truthfulness standard). The row-truth upgrade stays
      // on the same-team path below, which SUPERSEDES this retained fallback
      // rather than rendering beside it.
      //
      // The latch MERGES (#8249 review P1): the record is also the reveal's only
      // home, so it must never blank a live, not-yet-copied replacement minted
      // by an earlier rotate on this same team.
      const _status = e && e.status
      // #4721's split, read ONCE. A reply in hand carrying a 4xx status is a
      // DEFINITE refusal — the deterministic 409s roll the replacement back or
      // mint nothing, so there is no ambiguity to disclose — and 402 is the
      // over-cap case. Anything else (no status at all: fetch never produced a
      // response; or a 5xx) may be a LOST RESPONSE. `_definiteRefusal` is the
      // single expression both the latch and the branch dispatch read, so the
      // two can never drift apart.
      const _definiteRefusal = typeof _status === 'number' && _status >= 400 && _status < 500
      if (!_definiteRefusal) {
        const why = errorMessage(e)
        setRotateOutcomes((prev) => {
          const prior = (prev && prev[_teamAtCall]) || {}
          // #8255 (review P2): the slot holds ONE notice and that notice is
          // ROW-scoped (`… refresh the key list before relying on <row>`), so a
          // latch for a DIFFERENT row must not overwrite one that is still
          // unresolved. Overwriting it would be the same silent retire the
          // row-scoped clear was made to stop, moved to the write side: an
          // attempt that says nothing about row A would drop row A's unknown
          // outcome, and nothing re-establishes it. Retention is the
          // fail-conservative direction, the one `clearRotateAmbiguity` takes —
          // a true notice retained is a nuisance, a true notice dropped is the
          // defect this whole disclosure exists to close.
          //
          // The trade-off is stated so the next reader does not "simplify" this
          // back into an overwrite: the record carries ONE notice, so with two
          // lost responses on different rows of one team the OLDER unresolved
          // one wins. That does not silence the newer attempt — while the team
          // is still ours the row-truth message below lands in the transient
          // slot and the banner composes both (see `errorBannerText`). It is
          // lost only when the team was also left, which is the rarer case and
          // the one where the user cannot act on it anyway.
          //
          // Returning `prev` is a React bail-out — no re-render, no state write.
          if (prior.ambiguous && prior.ambiguousKeyId && prior.ambiguousKeyId !== keyId) return prev
          return {
            ...prev,
            [_teamAtCall]: {
              ...prior,
              ambiguous: `The rotate request failed${why ? ` (${why})` : ''}, and its outcome could not be confirmed — refresh the key list before relying on ${rowName}.`,
              // #8255 (review P2): the notice's SUBJECT, so the clearer can tell
              // a later attempt on this row (which resolves it) from an attempt
              // on a different row (which says nothing about this one) — and so
              // the latch above can refuse to overwrite another row's notice.
              ambiguousKeyId: keyId,
            },
          }
        })
      }
      if (orgIdRef.current !== _teamAtCall) return // stale switch — not our state, not our error
      // #4355: a rotate 402 means the org is OVER its limit (a 1-for-1
      // rotation is admitted BY construction, so the notice's copy describes
      // the over-cap state, not the old mint-then-revoke mechanism).
      // #4335: the "or upgrade" tail is only truthful when an upgrade path
      // exists, so the notice takes the same hasUpgrade flag as the create path.
      if (_status === 402) {
        setCapNotice(rotateCapNoticeFrom(e.message, team, teamHasUpgrade(team)))
        setError('')
      } else if (_definiteRefusal) {
        // #4721: a DEFINITE 4xx refusal is not a lost response — the reply is
        // in hand, and it is the server's OWN account of what happened to this
        // request. Both rotate 409s are known, deterministic outcomes: the
        // lost-claim race says the replacement was ROLLED BACK, and the
        // non-occupying refusal says nothing was minted at all. Running the
        // ambiguous branch on either one is a lie in the page: the re-read
        // finds the target row `revoked_at` set (the row really is dead — a
        // concurrent revoke or rotate killed it), so the completed-rotate copy
        // fires and tells the user a replacement exists whose value cannot be
        // shown. None does. Before #4355's single call this branch was
        // `setError(e.message)`, and that is exactly what a definite refusal
        // should keep: the server's precise detail.
        //
        // The refresh still belongs here (#4721 review). BOTH 409s say this
        // row's state changed server-side — the lost claim revoked it, and the
        // non-occupying refusal describes a row that is not live — so a branch
        // that only sets the message leaves the table rendering the row as
        // live directly above a banner that says otherwise. Refresh FIRST, then
        // set the message: the same ordering the ambiguous branch below uses,
        // and the reason the `error`-slot hazard does not bite here — `loadAll`
        // touches that slot only on ITS OWN failure, so the last write is the
        // server's detail. (`loadAll` does not rethrow today — the wrap is
        // defence for the invariant above: a future throw inside the refresh
        // must degrade to "no refresh", never to "the banner lost the reason".)
        // Statuses that are NOT a 4xx reply — no status at all
        // (a network failure: fetch never produced a response) or a 5xx — stay
        // genuinely ambiguous and keep the disclosure below.
        try {
          await loadAll('')
        } catch { /* keep the server detail last — see above */ }
        if (orgIdRef.current !== _teamAtCall) return
        // #8255 (review P2): THIS is where a definite refusal resolves a
        // retained ambiguity — not at attempt start. The attempt has just
        // completed the notice's own remedy (the key list was re-read, so the
        // row the notice told the user to re-check is now on screen), which is
        // the one thing that makes dropping it honest. Placed AFTER the
        // identity guard on purpose: a switch across this refresh returns above
        // and the notice stays latched for its owner, exactly as it does for a
        // 402 (no refresh) or a switch at the RTT.
        clearRotateAmbiguity(_teamAtCall, keyId)
        setError(e.message)
      } else {
        // #4355: any other failure may be a LOST RESPONSE, not a lost
        // request. The server creates the replacement and then revokes the
        // displaced row in ONE call, so a dropped/timed-out reply can leave
        // the old key revoked server-side, the replacement secret already
        // gone (reveal-once), and the table still rendering the row active —
        // while `e.message` would assert an outcome the client cannot know.
        // The two-call shape could not reach that state from a lost MINT
        // response (the revoke was a separate call it never made), so this is
        // a regression the single call introduces and the client must disclose.
        // Re-read the true state FIRST (the refresh owns the same `error`
        // slot, so it must run before the message is set), then say only what
        // the table shows. The identity guard mirrors the other stale-response
        // rules: a switch across this reload must not land under the new team.
        let rowsAfter = null
        try {
          rowsAfter = await loadAll('')
        } catch { /* loadAll owns its own error slot */ }
        if (orgIdRef.current !== _teamAtCall) return
        const after = Array.isArray(rowsAfter)
          ? rowsAfter.find((k) => (k.id || k.key_id) === keyId)
          : null
        if (after && after.revoked_at) {
          // The rotate DID complete: the row is revoked and the replacement's
          // plaintext was never delivered, so it cannot be shown.
          setError(`The rotate request did not return a usable response, and it may have completed: ${rowName} now shows as revoked, so a replacement key exists whose value cannot be shown. Revoke the unused replacement row and create a new key.`)
        } else {
          // The row is still listed active (or the refresh itself failed):
          // the outcome is genuinely unknown and a replacement may still exist.
          setError(`The rotate request failed (${e.message}), and its outcome could not be confirmed — ${rowName} is still listed as active, but a replacement may have been created. Refresh the key list before relying on this key.`)
        }
        // #8255: the team is still ours, so the transient slot now carries a
        // STRICTLY RICHER message than the retained fallback — it names the row
        // truth this branch just re-read ("now shows as revoked" /
        // "still listed as active"), which the fallback cannot know. Dropping
        // the fallback keeps ONE disclosure on screen instead of two variants of
        // the same notice. A switch during THIS refresh still returns at the
        // guard above, leaving the fallback latched for the owning team — that is
        // the case it exists for. Row-scoped (review P2): `after` was located by
        // THIS attempt's `keyId`, so the row truth that supersedes the notice is
        // this row's and the clearer is given the same subject.
        clearRotateAmbiguity(_teamAtCall, keyId)
      }
    } finally {
      setBusy(false)
    }
  }

  // #4342: rotate's replacement Copy — the seam that lost the create path's
  // key to `writeText('')` (a silent no-op that then cleared the only copy of a
  // live replacement, #2392 class). It never hands a non-string to the
  // clipboard: the plaintext is read through the same type guard the reveal
  // gate uses, and a falsy read returns before the clipboard is touched.
  async function copyRotatedKey() {
    const plaintext = rotateOutcome ? revealablePlaintext(rotateOutcome.plaintext) : ''
    if (!plaintext) return
    try {
      // #2735: clear the one-time plaintext ONLY after the clipboard write
      // resolves. The old key is already revoked, so a failed write that still
      // cleared the reveal would destroy the only copy of the live replacement.
      // #4429: clear THIS team's plaintext only, and only the plaintext — an
      // outcome retained for another team is not this button's to destroy, and
      // the partial-state `warning` is not a secret and must outlive the copy
      // (it is the user's only notice that a key is still live).
      await navigator.clipboard.writeText(plaintext)
      setRotateOutcomes((prev) => {
        const cur = prev[currentOrgId]
        if (!cur) return prev
        return { ...prev, [currentOrgId]: { ...cur, plaintext: '', expiresAt: null } }
      })
    } catch {
      // Keep it visible + select it for a manual copy (mirrors revealKey's
      // fallback and copyNewKey's).
      const el = document.querySelector('.new-key .key-value')
      if (el) {
        const range = document.createRange()
        range.selectNodeContents(el)
        const sel = window.getSelection()
        sel.removeAllRanges()
        sel.addRange(range)
      }
    }
  }

  async function toggleKeyEnabled(keyId, currentEnabled) {
    // #1148-ux review: enable/disable an API key. Server PATCH flips the
    // key's enabled flag (default true = new keys are on). Optimistic local
    // update; revert on error. A disabled key stops authenticating but stays
    // listed (re-enabled anytime).
    setCapNotice('')
    setError('')
    const next = !currentEnabled
    // Round-20: capture the team at call — a mid-flight switch must not land
    // the response/error under the new team's header (mirrors renameKey).
    const _teamAtCall = currentOrgId
    setKeys((prev) => prev.map((k) => k.id === keyId ? { ...k, enabled: next } : k))
    try {
      // #2230: session-mode key-management PATCH pins the SELECTED team —
      // the server PATCH honors ?org_id= membership-checked (fail-closed on
      // a key outside the pinned team), so a multi-membership user on a
      // non-first team toggles the key their table shows, never the default
      // membership's (mirrors #2167 rule-4 create-side pin). The endpoint is
      // session-only (#1148 — a raw key 401s here), so the session-gated
      // pin covers the only reachable auth surface.
      const q = (sessionTokenRef.current && _teamAtCall) ? `?org_id=${encodeURIComponent(_teamAtCall)}` : ''
      const updated = await api(`/v1/team/keys/${keyId}${q}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        useSession: true,  // #1148: management → session JWT when signed in
        body: JSON.stringify({ enabled: next }),
      })
      if (orgIdRef.current !== _teamAtCall) return // stale switch — don't touch the new team's state
      if (updated && (updated.id || updated.key_id)) {
        setKeys((prev) => prev.map((k) => k.id === keyId ? { ...k, enabled: updated.enabled !== false } : k))
      }
    } catch (e) {
      if (orgIdRef.current !== _teamAtCall) return // stale switch — error belongs to the old team
      setKeys((prev) => prev.map((k) => k.id === keyId ? { ...k, enabled: currentEnabled } : k))
      setError((e && e.message) || `Couldn't toggle the key — try again.`)
    }
  }

  async function renameKey(keyId, name) {
    // key-label: PATCH the key's name via the same session-authed endpoint as
    // the enabled toggle (PATCH /v1/team/keys/{id}, body {name}). Optimistic
    // local update; revert on error. Empty/whitespace → unnamed (server
    // stores NULL). 64-char cap mirrors the server's KEY_NAME_MAX.
    // Round-28 (code-review P1): send ONLY {name} — echoing a stale `enabled`
    // snapshot could silently re-enable a key disabled in another session/
    // tab (rename must never touch auth state). Round-20: capture the team at
    // call; a stale rename's error must not land under the new team's header.
    const _teamAtCall = currentOrgId
    setEditingKeyId(null)
    setError('')
    const next = (name || '').trim().slice(0, 64) || null
    const cur = keys.find((k) => k.id === keyId)
    // No-op guard: also dedupes the Enter→blur double-fire (blur after Enter
    // sees the label already applied via the optimistic update's re-render).
    if (!cur || (cur.name || null) === next) return
    const prevName = cur.name || null
    setKeys((ks) => ks.map((k) => k.id === keyId ? { ...k, name: next } : k))
    try {
      // #2230: pin the SELECTED team on the rename PATCH (session mode) —
      // the URL is built from the at-call team so a mid-flight switch can
      // never target the new team's key nor the default membership's (the
      // post-await staleness guard below then drops the stale response).
      const q = (sessionTokenRef.current && _teamAtCall) ? `?org_id=${encodeURIComponent(_teamAtCall)}` : ''
      const updated = await api(`/v1/team/keys/${keyId}${q}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        useSession: true,  // #1148: management → session JWT when signed in
        body: JSON.stringify({ name: next }),
      })
      if (orgIdRef.current !== _teamAtCall) return // stale switch — don't touch the new team's state
      if (updated && (updated.id || updated.key_id)) {
        setKeys((ks) => ks.map((k) => k.id === keyId ? { ...k, name: next } : k))
      }
    } catch (e) {
      if (orgIdRef.current !== _teamAtCall) return // stale switch — error belongs to the old team
      setKeys((ks) => ks.map((k) => k.id === keyId ? { ...k, name: prevName } : k))
      setError((e && e.message) || `Couldn't rename the key — try again.`)
    }
  }

  async function revokeKey(keyId, opts = {}) {
    // Round-20 (P2): capture team at call — a mid-flight switch must not land
    // the old team's key table under the new header.
    const _teamAtCall = currentOrgId
    const row0 = (keys || []).find((k) => (k.id || k.key_id) === keyId)
    // #2246 (PM-1): the confirm names the row (name · prefix · created) so a
    // one-click trash never silently kills an agent key the user cannot
    // identify (rows are hash-only; names may be unset).
    if (!opts.skipConfirm && !confirm(`Revoke ${keyRowDisclosure(row0, 'this API key')}? Applications using it will stop working.`)) return
    setCapNotice('')
    setError('')
    try {
      // #2246 (ADR-010): the rule-7 slot-aware clear (heldKeyClearState) is
      // DELETED — the browser never holds key material, so a revoke has
      // nothing to clear (the KEY_STORAGE slot was purged at session
      // resolution; logout wipes it). #2230: pin the SELECTED team on the
      // revoke DELETE (session mode) — the server resolves the session team
      // from memberships[0] without it, so a multi-membership user whose
      // selected team ≠ first membership got 403 "Not your API key"
      // revoking their own key (mirrors #2167 rule-4 create-side pin + the
      // toggle/rename PATCH pins; the session lane honors it
      // membership-checked). Key-mode (no session JWT) stays unpinned.
      const q = (sessionTokenRef.current && _teamAtCall) ? `?org_id=${encodeURIComponent(_teamAtCall)}` : ''
      await api(`/v1/team/keys/${keyId}${q}`, { method: 'DELETE', useSession: true })
      // Round-20: bail after the DELETE — a switch already reloaded the new
      // team's state; skip the stale loadAll entirely.
      if (orgIdRef.current !== _teamAtCall) return
      // #2246 (review, P2): revoke-to-empty clears the matching in-memory
      // plaintext BEFORE the reload. loadAll landing keys=[] must read as
      // "not loaded" to the row-truth effect below (it gates on
      // keys.length === 0 to preserve the pre-load welcome reveal) — so
      // revoking the LAST/ONLY key would otherwise leave
      // welcomeKey/wizardDurableKey alive past their row's death: the
      // overview "live" claims and the connect step keep embedding the
      // REVOKED key (an empty-tail the effect cannot see). The direct
      // prefix clear closes it. #4355 note: rotate no longer reaches here (it
      // is ONE call to /rotate, which revokes the displaced row server-side),
      // so `regenerateKey` performs this SAME prefix clear itself — the
      // replacement is delivered through `rotateOutcomes`, and the welcome
      // plaintext must not survive its own row's rotation.
      if (row0 && row0.key_prefix) {
        if (welcomeKey && welcomeKey.startsWith(row0.key_prefix)) setWelcomeKey('')
        if (wizardDurableKey && wizardDurableKey.startsWith(row0.key_prefix)) setWizardDurableKey('')
      }
      await loadAll()
    } catch (e) {
      // Round-18/20: a stale revoke's error must not land under the new team
      if (!_teamAtCall || orgIdRef.current === _teamAtCall) setError(e)
    }
  }

  // #2246 (ADR-010): the client-side key-recovery flow (recoverKey, the last
  // POST /v1/session/key consumer) is DELETED — it was UI-dead (the "Lost your
  // key?" affordance was removed in #1148; zero call sites) and its held-key
  // install would violate the never-hold invariant if ever re-wired. The POST
  // /v1/session/key endpoint + the recovery purpose remain for non-dashboard
  // consumers (selfhost keyless teams, SDK/CLI, contract suites); dashboard
  // users create/rotate keys from the API Keys tab (each shown once).
  // keys[] stays unfiltered in state so managedKeys (the isManagedKey render
  // filter below) and durableConnectKey's rows-resolution keep working off
  // the full payload (#2246). #2426: managedKeys now INCLUDES expiring
  // durable rows (bootstrap-exclusion only), so the table shows their
  // Expires column state (soon/expired tombstones stay listed).
  const managedKeys = (keys || []).filter(isManagedKey)
  const activeManagedKeys = managedKeys.filter((k) => !k.revoked_at)
  const revokedManagedKeys = managedKeys.filter((k) => k.revoked_at)
  const visibleManagedKeys = showRevokedKeys
    ? [...activeManagedKeys, ...revokedManagedKeys]
    : activeManagedKeys

  // #2246 (review, P1): row-truth invalidation of in-memory plaintext. Post-
  // #2246 the keys-table actions are uniform one-click (Rotate/revoke/disable
  // on every durable row) — rotating/revoking/disabling the row whose
  // plaintext we hold in memory (welcomeKey — the first-timer's shown-once
  // reveal — or wizardDurableKey — a connect-step mint/paste) must invalidate
  // that in-memory plaintext so the snippet/connect surfaces re-gate. The
  // deleted classifyHeldKey drop hook owned this invariant pre-#2246 (the
  // held slot was cleared when its row died); with no held slot these state
  // strings are the only key material left, so the keys-table reload is the
  // row-truth source. #4371: the RULE is not declared here — the effect
  // resolves the row and hands it to `heldRowEmbeddable` (sessionKey.js), the
  // ONE declaration `durableConnectKey`'s welcome-stale tail also consumes
  // (the two used to inline the same predicate, held together by prose only).
  // Guard: keys null/[] = not loaded yet — do nothing, so the pre-load welcome
  // reveal is never cleared (the provisioned row IS in the loadAll response
  // after finishWelcomeLoads). Deps [keys] only: a clear changes
  // welcomeKey/wizardDurableKey, never keys, so no loop.
  React.useEffect(() => {
    if (!keys || keys.length === 0) return
    const rowFor = (plaintext) => {
      if (!plaintext) return null
      return keys.find((k) => k && k.key_prefix && plaintext.startsWith(k.key_prefix)) || null
    }
    for (const [plaintext, clear] of [[welcomeKey, setWelcomeKey], [wizardDurableKey, setWizardDurableKey]]) {
      if (!plaintext) continue
      const r = rowFor(plaintext)
      // A bootstrap/expiring row is dead for embedding too — a 24h session
      // credential (or any expiring row) must never back an embed, so a
      // plaintext whose row later resolves to one is invalidated like any
      // revoked/disabled row. First-timer welcome keys are provisioned
      // (created_via 'provisioned'), so this never fires on the legit reveal.
      if (!heldRowEmbeddable(r)) clear('')
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [keys])

  // #714 (main): session detail view
  async function fetchSessionDetail(sessionId) {
    setDetailLoading(true)
    setSessionDetailError(null)
    try {
      // #2002 (W6): the Settings transcript View (DE2E-11) reads on the
      // session JWT + the selected team (multi-membership parity with
      // list_sessions' ?org_id= pin — a stale team's detail must never
      // land under the current team's Settings home).
      const detail = await api(`/v1/sessions/${encodeURIComponent(sessionId)}${onboardingTeamQ()}`, { useSession: true })
      if (detail && detail.session === null) {
        // #1591 graph fail-soft: the server could not read the graph —
        // honest inline error, never a fabricated empty transcript.
        setSessionDetail(null)
        setSessionDetailError('Could not load this session right now — try again in a moment.')
        return null
      }
      setSessionDetail(detail)
      setSelectedSessionId(sessionId)
      return detail
    } catch (e) {
      setSessionDetail(null)
      setSessionDetailError((e && e.message) || 'Could not load this session.')
      return null
    } finally {
      setDetailLoading(false)
    }
  }

  function clearSessionDetail() {
    setSelectedSessionId(null)
    setSessionDetail(null)
    setSessionDetailError(null)
  }

  // #3520 (§8): the Captured-sessions card's retry. Re-runs the SAME overview
  // read the card is fed from (`refreshTeam` — the /v1/sessions and onboarding
  // reads are one batched call), through the same seq guard every other refresh
  // caller uses, so a retry cannot land a stale team's rows. Failure is already
  // recorded in `sessionsLoaded`/`error` by `loadAll` — nothing to catch here
  // beyond not producing an unhandled rejection.
  function retrySessions() {
    refreshTeam('', undefined, teamRefreshSeqRef.current).catch(() => {})
  }

  // #2002 (W6): delete a captured session (Settings Captured-sessions home,
  // DE2E-11). DELETE /v1/sessions/{id} removes the transcript + extracted
  // memory nodes AND the capture receipt when it was the bucket's last
  // session (server recompute). The list mutates locally via the pure
  // removeSession filter (no refetch race), then onboarding refreshes so the
  // Memory-sources capture-status rows reflect the server's receipt cleanup.
  async function deleteCapturedSession(sessionId) {
    if (sessionDeletingId) return // single-flight: one delete at a time
    setSessionDeletingId(sessionId)
    setSessionsActionError(null)
    try {
      await api(`/v1/sessions/${encodeURIComponent(sessionId)}${onboardingTeamQ()}`, { method: 'DELETE', useSession: true })
      setSessions((prev) => removeSession(prev, sessionId))
      if (selectedSessionId === sessionId) clearSessionDetail()
      await refreshOnboarding()
    } catch (e) {
      setSessionsActionError((e && e.message) || 'Could not delete this session — try again.')
    } finally {
      setSessionDeletingId(null)
    }
  }

  // #9660 polish: the connect-step sentence embeds this ("…, created <date>)").
  // `toLocaleString()` renders as `23/10/2026, 17:03:35` — an ambiguous day/month
  // order in most of the world and seconds nobody needs in running copy. The
  // table columns keep the full form; the SENTENCE takes a stable, unambiguous
  // one (`23 Oct 2026`), built from explicit parts so it does not drift with the
  // viewer's locale.
  const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
    'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
  function fmtDateShort(iso) {
    if (!iso) return '—'
    const d = new Date(iso)
    if (Number.isNaN(d.getTime())) return iso
    return `${d.getDate()} ${MONTHS[d.getMonth()]} ${d.getFullYear()}`
  }

  function fmtTime(iso) {
    if (!iso) return '—'
    try {
      return new Date(iso).toLocaleString()
    } catch {
      return iso
    }
  }

  // #2784: group the backup pool once per payload (O(pool)), not per row.
  // Declared before App's first early return (:5734) so the hook runs on
  // every render — hooks may not be skipped by a conditional return.
  const graphBackups = React.useMemo(
    () => graphBackupSummary(backupInfo && backupInfo.backups), [backupInfo])

  // #2784: entering the Graphs tab refreshes the pool, so the Last-backup
  // column is not stale from login. Fires on the tab TRANSITION only — two
  // reasons this is not keyed on `[tab, currentOrgId]` (review): (1) a team
  // switch while this tab is open would otherwise fire a second concurrent
  // /backups read alongside switchTeam's own load, and the two same-team
  // responses can land out of order; (2) loadBackups is re-created every
  // render, so listing it in the deps would refetch after its own setState —
  // an infinite loop. The team is read from the ref at call time.
  const prevTabForBackupsRef = React.useRef(tab)
  React.useEffect(() => {
    const entered = prevTabForBackupsRef.current !== 'access' && tab === 'access'
    prevTabForBackupsRef.current = tab
    if (entered && orgIdRef.current) loadBackups('').catch(() => {})
  }, [tab])

  // #17585: Team/Enterprise Advanced Permission Management hook (declared
  // unconditionally before any early returns per Rules of Hooks).
  const activePermissionsOrgId = currentOrgId || team?.org_id || team?.id || ''
  const permGraphRows = selectorGraphs(graphs)
  const effectivePermGraphId = permGraphRows.length > 0
    ? (permGraphRows.some((g) => g.graph_id === permGraphId) ? permGraphId : permGraphRows[0].graph_id)
    : (graphsStatus === 'ok' ? 'default' : (permGraphId || 'default'))
  React.useEffect(() => {
    if (graphsStatus !== 'ok' || !permGraphId) return
    if (!permGraphRows.some((g) => g.graph_id === permGraphId)) {
      setPermGraphId(permGraphRows[0]?.graph_id || '')
    }
  }, [graphsStatus, permGraphId, graphs])
  const permData = usePermissionsData({
    permRequest: api,
    orgId: activePermissionsOrgId,
    graphId: effectivePermGraphId,
    enabled: Boolean(
      authed
      && team
      && isOwnerAdmin
      && (tab === 'access' || isAdvancedPermissionsTier(team)),
    ),
  })
  const connectedAgentsSession = useConnectedAgentsSession(Boolean(authed && authMode === 'session'))

  const permissionsOrgId = currentOrgId || team?.org_id || team?.id
  const advancedPermissions = !permData.unsupported && isAdvancedPermissionsTier(team, permData.config?.entitled === true)
  const baseAccessSubTabs = accessSubTabsForTier(team, {
    permEntitled: permData.config?.entitled === true,
    permUnsupported: !advancedPermissions && isAdvancedPermissionsTier(team, permData.config?.entitled === true),
    memberCount: Array.isArray(members) ? members.length : 0,
    isOwnerAdmin,
  })
  const effectiveAccessSubTab = baseAccessSubTabs.some((t) => t.id === accessSubTab)
    ? accessSubTab
    : (accessSubTab === 'people' ? 'people' : baseAccessSubTabs[0].id)
  const accessSubTabs = (
    effectiveAccessSubTab === 'people' && !baseAccessSubTabs.some((t) => t.id === 'people')
      ? [
        baseAccessSubTabs[0],
        { id: 'people', label: 'Collaborators' },
        ...baseAccessSubTabs.slice(1),
      ]
      : baseAccessSubTabs
  )

  // Reconcile persisted one-time Public API key only when its backing endpoint
  // is explicitly revoked or loses all of its published Spaces (e.g. deleted
  // under Graphs & Spaces). Transient omissions in a stale config snapshot
  // never discard an unacknowledged one-time key.
  React.useEffect(() => {
    const orgId = permissionsOrgId
    if (!orgId) return
    const issued = publicApiKeysByOrg[orgId]
    if (!issued) return
    const cfg = permData.config
    if (!cfg || (cfg.org_id && cfg.org_id !== orgId)) return
    const issuedScopes = Array.isArray(issued.allowed_scope_ids) ? issued.allowed_scope_ids : []
    const deletedSpaces = permData.deletedSpaceIds
    const lostAllSpaces = Boolean(
      issuedScopes.length > 0
      && deletedSpaces
      && deletedSpaces.size > 0
      && issuedScopes.every((sid) => deletedSpaces.has(sid)),
    )
    if (lostAllSpaces) {
      setPublicApiKeysByOrg((prev) => withIssuedKey(prev, orgId, null))
      permData.clearEndpointFeedback?.('create')
      return
    }
    const serverSnap = permData.serverEndpointsSnapshot
    if (serverSnap && !permData.loading && !permData.mutating && !permData.error) {
      const explicitlyRevoked = Boolean(
        (issued.key_id && serverSnap.revokedKeyIds?.has(issued.key_id))
        || (!issued.key_id && issued.slug && serverSnap.revokedSlugs?.has(issued.slug)),
      )
      if (explicitlyRevoked) {
        setPublicApiKeysByOrg((prev) => withIssuedKey(prev, orgId, null))
        permData.clearEndpointFeedback?.('create')
      }
    }
  }, [
    permissionsOrgId,
    publicApiKeysByOrg,
    permData.config,
    permData.deletedSpaceIds,
    permData.serverEndpointsSnapshot,
    permData.loading,
    permData.mutating,
    permData.error,
    permData.clearEndpointFeedback,
  ])

  const graphDeleteArmed = tab === 'access' && effectiveAccessSubTab === 'graphs' && roleIsOwnerAdmin() && !!confirmDeleteId
    && graphs.some((g) => g.graph_id === confirmDeleteId)
  React.useEffect(() => {
    if (!graphDeleteArmed || typeof document === 'undefined') return undefined
    const el = graphDeleteDialogRef.current
    if (!el) return undefined
    const release = applyBackgroundInert(el, document)
    graphDeleteInertRef.current = release
    if (typeof el.focus === 'function'
      && !(el.contains && el.contains(document.activeElement))) el.focus()
    return () => { graphDeleteInertRef.current = null; release() }
  }, [graphDeleteArmed])
  const otherBlockingModalOpen = Boolean(
    exportDialog.open || reauthOpen || keyModalOpen || packsGraphId || createTeamOpen || revealKey,
  )
  React.useEffect(() => {
    if (!confirmDeleteId) return
    const onGraphsView = tab === 'access' && effectiveAccessSubTab === 'graphs' && roleIsOwnerAdmin()
    if (!onGraphsView || otherBlockingModalOpen) {
      if (graphDeleteInertRef.current) graphDeleteInertRef.current()
      graphDeleteRestoreRef.current = null
      setConfirmDeleteId(null)
      setDeleteConfirmTyped('')
    }
  }, [confirmDeleteId, tab, effectiveAccessSubTab, teams, currentOrgId, otherBlockingModalOpen])

  if (checking) {
    return (
      <div className="auth-wrap">
        <div className="auth-card">
          <div className="logo">Tortoise</div>
          <h1>Dashboard</h1>
          <p className="dim">Checking your session…</p>
        </div>
      </div>
    )
  }

  if (!authed) {
    // #1494/#1511: the dashboard NEVER shows a login/key-only screen. The
    // head gate + mount effect redirect every no-session/no-claim visitor to
    // /auth instantly. This render is reachable only when claim-intent is in
    // flight (paste tt_ → OAuth → claim; D2) — the claim-paste screen — or
    // the split-second before the redirect lands (the shell).
    const claimIntent = claimIntentInFlight()
    if (!claimIntent) {
      // #1559: a mount failure (429/5xx on session resolution or team
      // load — #2246: no session-key mint runs in the
      // !authed mount window) renders a REAL error card with a retry —
      // never the silent "Redirecting…" shell (which only ever
      // accompanied an ACTUAL navigation).
      if (mountError) {
        return (
          <div className="auth-wrap">
            <div className="auth-card">
              <div className="logo">Tortoise</div>
              <h1>Dashboard</h1>
              <div role="alert">
                <p className="error">{mountError}</p>
                {initialMapRoute?.orgId && <p><a href="/">Open my dashboard</a></p>}
                {suspended && suspended.appeal_url ? (
                  // #308: the appeal CTA must be reachable even when the
                  // team is suspended pre-render (the authed banner is not
                  // reachable in this state — review P2).
                  <p className="dim" style={{ marginTop: 12 }}>
                    <a href={suspended.appeal_url} target="_blank" rel="noreferrer">Appeal the suspension →</a>
                  </p>
                ) : null}
                <button type="button" className="btn-submit" onClick={() => window.location.reload()}>Try again</button>
                <p className="dim" style={{ marginTop: 12 }}>
                  Still stuck? Contact <a href="mailto:hello@premiselabs.co">hello@premiselabs.co</a>.
                </p>
              </div>
            </div>
          </div>
        )
      }
      // Redirect shell — the mount effect's bounceToAuth() owns the redirect.
      return (
        <div className="auth-wrap">
          <div className="auth-card">
            <div className="logo">Tortoise</div>
            <h1>Dashboard</h1>
            <p className="dim">Redirecting to the sign-in page…</p>
          </div>
        </div>
      )
    }
    // Claim-paste: an unclaimed team's key is pasted HERE (the /auth exchange
    // funnels ANON_TEAM_NO_OWNER → ?claim=1; the raw key never crosses
    // origins — it is re-collected on this origin, #1082). The paste wires
    // apiKeyRef.current so claimSignIn/claimEmailPassword work unchanged.
    const handlePasteKey = (e) => { setApiKey(e.target.value); apiKeyRef.current = e.target.value.trim(); setClaimError('') }
    return (
      <div className="app">
        <header>
          <div className="logo">Tortoise</div>
        </header>
        <main>
          <div className="protect-banner protect-full">
            <h2 className="protect-banner-title">🔑 Claim your organization</h2>
            <p>
              Paste the key for your unclaimed organization, then attach a login to
              finish setting up your account.
            </p>
            <div className="inline-form claim-email-form">
              <input
                type="password"
                placeholder="tt_..."
                aria-label="API key"
                value={apiKey}
                onChange={handlePasteKey}
                autoFocus
                autoComplete="one-time-code"
              />
            </div>
            <div className="claim-actions">
              <button onClick={() => claimSignIn('github')} disabled={claimBusy}>
                {claimBusy ? 'Redirecting…' : 'Connect GitHub'}
              </button>
              <button onClick={() => claimSignIn('google')} disabled={claimBusy}>
                Connect Google login
              </button>
              <button className="ghost" onClick={() => setClaimShowEmail(!claimShowEmail)} disabled={claimBusy}>
                Connect email and password
              </button>
            </div>
            {claimShowEmail && (
              <form
                className="inline-form claim-email-form"
                onSubmit={(e) => { e.preventDefault(); claimEmailPassword() }}
              >
                <input
                  type="email"
                  placeholder="you@example.com"
                  aria-label="Email"
                  value={claimEmail}
                  onChange={(e) => { setClaimEmail(e.target.value); setClaimError('') }}
                  autoComplete="email"
                />
                <input
                  type="password"
                  placeholder="Password (min 6 chars)"
                  aria-label="Password"
                  value={claimPassword}
                  onChange={(e) => { setClaimPassword(e.target.value); setClaimError('') }}
                  autoComplete="new-password"
                  minLength={6}
                />
                <button type="submit" disabled={claimBusy || !claimEmail.includes('@') || claimPassword.length < 6}>
                  {claimBusy ? 'Connecting…' : 'Connect email & password'}
                </button>
              </form>
            )}
            {claimError && <p className="error" role="alert">{claimError}</p>}
            <p className="dim">
              <a href="/auth">← Back to sign in</a>
            </p>
          </div>
        </main>
      </div>
    )
  }

  // #1148-ux review: the dashboard is SESSION-gated. A key-login user on a
  // CLAIMED team is redirected to session sign-in (key login is only a
  // bootstrap for anonymous teams). An ANON team sees the full-page Protect
  // screen (the path to session auth) — no tabs, no content.
  if (authed && authMode !== 'session' && team && !team.anon) {
    // Claimed team via key login → require session. Redirect to sign-in.
    return (
      <div className="auth-wrap">
        <div className="auth-card">
          <div className="logo">Tortoise</div>
          <h1>Dashboard</h1>
          <p className="dim">
            This team requires a GitHub/Google sign-in to manage the dashboard
            (API keys remain valid for graph operations).
          </p>
          <p className="dim small">
            <a href="/auth" target="_blank" rel="noreferrer">
              Sign in with GitHub or Google →
            </a>
          </p>
        </div>
      </div>
    )
  }
  if (authed && authMode !== 'session' && team && team.anon) {
    // ANON team via key login → full-page Protect screen (connect a login to
    // get session access). No tabs, no content — session is the gate.
    return (
      <div className="app">
        <header>
          <div className="logo">Tortoise</div>
        </header>
        <main>
          <div className="protect-banner protect-full">
            <h2 className="protect-banner-title">🔐 Protect your account</h2>
            <p>
              Attach your GitHub or Google account to enable key rotation and
              recovery. Otherwise your account is unrecoverable if you lose your
              API key.
            </p>
            <div className="claim-actions">
              <button onClick={() => claimSignIn('github')} disabled={claimBusy}>
                {claimBusy ? 'Redirecting…' : 'Connect GitHub'}
              </button>
              <button onClick={() => claimSignIn('google')} disabled={claimBusy}>
                Connect Google login
              </button>
              <button className="ghost" onClick={() => setClaimShowEmail(!claimShowEmail)} disabled={claimBusy}>
                Connect email and password
              </button>
            </div>
            {claimShowEmail && (
              <form
                className="inline-form claim-email-form"
                onSubmit={(e) => { e.preventDefault(); claimEmailPassword() }}
              >
                <input
                  type="email"
                  placeholder="you@example.com"
                  aria-label="Email"
                  value={claimEmail}
                  onChange={(e) => { setClaimEmail(e.target.value); setClaimError('') }}
                  autoComplete="email"
                />
                <input
                  type="password"
                  placeholder="Password (min 6 chars)"
                  aria-label="Password"
                  value={claimPassword}
                  onChange={(e) => { setClaimPassword(e.target.value); setClaimError('') }}
                  autoComplete="new-password"
                  minLength={6}
                />
                <button type="submit" disabled={claimBusy || !claimEmail.includes('@') || claimPassword.length < 6}>
                  {claimBusy ? 'Connecting…' : 'Connect email & password'}
                </button>
              </form>
            )}
            {claimError && <p className="error" role="alert">{claimError}</p>}
            <p className="dim small">
              Prefer zero-email? You can keep using your API key for graph
              operations — this is only about dashboard access.
            </p>
          </div>
        </main>
      </div>
    )
  }

  // #1287: welcome-as-dashboard-subpage — first-time users land on
  // app.premiselabs.co/welcome after signup (welcome.html did the
  // provisioning + key reveal-once; this is the in-dashboard onboarding:
  // chooser + routes to the API Keys tab where the key lives).
  // #1643/#1692: the re-entry card covers EVERY empty-graph state —
  // graph_ready may be false (missing graph — the seed write recovers it)
  // or true with 0 points. It re-opens the wizard at step 0 (harness).
  // When it shows, the legacy empty-state cards hide.
  const showReentryCard = !welcomeMode && !onboardingComplete &&
    team && (team.point_count ?? 0) === 0 && !wizardDone
  // #4628: ONE derivation of "this Organization has no graph yet" — the fact the
  // Overview's graph-missing card renders from AND the fact the resume door needs
  // (a collapsed/complete FLOW verdict cannot name a next step when there is no
  // graph to connect to; see `resumeStep`'s #4628 block). Both read THIS value, so
  // the card and the door cannot disagree about whether the graph exists.
  const overviewGraphMissing =
    !!team && team.graph_ready === false && (team.point_count ?? 0) === 0
  // The build-fork re-entry lead-in is used by BOTH re-entry arms (existing-key
  // and no-key) — one literal, so they cannot drift. #4637: it now lives in
  // `onboardingEmptyStateKeyNote.js` beside the notes (and the owner arms) that
  // consume it, together with the other four lead-ins.
  // #1831 P2-1 / #2246: the wizard's setup commands embed the user's key —
  // never emit `Bearer ` with an empty key; fall back to a create-a-key
  // message instead (see the wizard step-0 render below).
  // #1998 fold-in (PR #2161 finding): the embedded key must be DURABLE — a
  // bootstrap access credential (created_via 'bootstrap', expires_at =
  // now+24h) stops authenticating within a day and would kill any agent
  // configured with it. #2246 (ADR-010): the browser never holds such a
  // credential (the "minted at login" holder is gone) — the gate sources
  // from the usable durable ROWS or the first-timer welcomeKey, and
  // wizardDurableKey = a durable key minted (or pasted) at the connect step
  // this session. A bootstrap/unknown key is NEVER embedded; the connect step
  // shows the durable-key gate (mint via POST /v1/team/keys or route to the
  // API Keys tab) instead.
  // #2246 (ADR-010): session mode passes apiKey '' (no held key) —
  // durableConnectKey resolves the gate from the keys-table ROWS
  // (usableDurableRows): 'welcome' (first-timer reveal) or wizardDurableKey
  // supply the embeddable plaintext; otherwise the gate copy routes to
  // create/rotate/paste ('rows-durable' when a usable durable exists, 'none'
  // when not).
  const durableConnect = durableConnectKey(welcomeKey, '', keys)
  // #3783: the connect step's source-aware key gate. `durableConnect.source`
  // already distinguishes 'rows-durable' (a usable row exists; its plaintext
  // is not held) from 'none' (no key at all) — the wizard used to collapse
  // both into the mint CTA, so an org whose key was provisioned at creation
  // got a SECOND key minted here, spending the free tier's 2-key allowance on
  // a key the user never chose to create, while the Overview (reading this
  // same source) said an existing key was usable. Consumed by
  // `wizardKeyAffordance` below.
  const connectGate = connectKeyGate(welcomeKey, keys, keysLoaded, !!keysLoadError)
  // #4637: the Overview empty-state cards' "the Organization's key is already
  // live" state is NOT decided here. `ownerCardProps` (note module) derives it
  // from the gate — ONE authority — and `keyTabAffordance` derives the re-entry
  // card's API Keys affordance from the same fact, so both are values the note
  // module's render tests execute. This file supplies the gate and the
  // in-memory `snippetKey` (welcomeKey || apiKey, below) and holds no key-state
  // branch of its own: `snippetKey` is NOT accepted as a live-key signal (the
  // in-memory `welcomeKey` reveal is truthy after its row is
  // revoked/disabled/rotated, while `durableConnectKey`'s row-truth check drops
  // it and the gate resolves 'mint'/'existing' — so the card could claim a key
  // was live while the connect step had none to offer). The graph-missing
  // card's snippet branch reads the gate's held plaintext (`connectGate.key`)
  // instead: `keyIsLive` is true in mode 'existing', where the gate deliberately
  // holds no plaintext at all. (No localStorage is involved: the legacy key slot
  // was removed in #2246 and mintTripwire.test.js pins its absence.)
  const harnessKey = wizardDurableKey || durableConnect.key || ''
  // #3728: `welcomeHasOrg` is declared ABOVE (next to the step-announcement
  // effect, so it can be one of that effect's deps) — see the derivation there.
  // The org name shown in the welcome header/step-1 summary is the CURRENT
  // team's name — welcomeOrgName (the first-run provision) only wins right
  // after creation, before loadTeams pins `team` (code-review P2: a stale
  // welcomeOrgName across a team switch must never label the wrong org).
  const shownOrgName =
    (welcomeTeamReady && welcomeOrgName) ||
    (team && team.org_name) ||
    (Array.isArray(teams)
      ? ((teams.find((t) => t.org_id === orgIdRef.current) || teams[0] || {}).org_name || '')
      : '') || ''
  // #2005 (W9): THE resume door. Every re-entry affordance (the header Setup
  // pill, the re-entry card's Continue-setup CTA, the Settings Setup guide's
  // Resume setup) opens the wizard through THIS function, so the doors cannot
  // drift: the entry step is derived once (wizardResume.js) from the per-org
  // projection the door is rendered from. It replaces the three hardcoded
  // `setWizardStep(0)` calls — the #2327 defect ("resume setup goes back to
  // creating a new org again"; #2327 was closed as a duplicate of #2005 with
  // its evidence transferred).
  //
  // The step is computed from the SAME `onboarding` value the Setup-guide card
  // renders, so the landing always agrees with the N-of-4 the user just read —
  // no second store, no persisted client step (DM-1 keeps the completed-step
  // edges canonical). #4628 adds ONE more input, and it is not a client step: the
  // GRAPH fact (`overviewGraphMissing`), because a FLOW verdict cannot speak for
  // the graph. An Organization whose onboarding ran but whose graph does not
  // exist resumes at CONNECT rather than DONE — the step whose write creates the
  // graph; see `resumeStep`'s #4628 block for the precedence.
  //
  // `onboardingRefreshedAtDoneRef` is reset on entry so the existing
  // step-3 landing refresh re-reads the server projection on this visit (its
  // once-per-landing latch, see the effect near its declaration).
  function syncTabHash(nextTab, opts = {}) {
    if (typeof window === 'undefined') return
    const norm = normalizeNavTarget(nextTab, opts)
    if (!norm) return
    if (norm.tab === 'map' && !norm.knowledgeSources && !opts.mapRoute) return
    const nextHash = (norm.tab === 'map' && opts.mapRoute)
      ? buildMapHash(opts.mapRoute)
      : buildDashboardHash(norm)
    if (window.location.hash === nextHash) return
    programmaticTabChangeRef.current = false
    window.history.pushState({ tab: norm.tab }, '', nextHash)
  }
  function goTab(nextTab, opts = {}) {
    setTab(nextTab, opts)
    syncTabHash(nextTab, opts)
  }
  function openResumeWizard() {
    setWizardPaused(false)
    onboardingRefreshedAtDoneRef.current = false
    setWizardStep(resumeStep(onboarding, { hasOrg: welcomeHasOrg, graphMissing: overviewGraphMissing }))
    setWelcomeMode(true)
    if (window.location.hash !== SETUP_HASH) {
      // The setup overlay owns no tab-sync consumer; clear the guard so the
      // first Back (or Safari's pushState popstate) is processed normally.
      programmaticTabChangeRef.current = false
      window.history.pushState(
        { setup: true, returnHash: window.location.hash || '#/keys' },
        '', SETUP_HASH)
    }
  }

  // #2328/#2912: the connect step renders one of two Codex surfaces — 'codex'
  // (CLI) or 'codexDesktop' (GUI). The surface IS the leaf harness value now,
  // so this is an identity mapping kept as the single read-point for every
  // per-harness lookup below (the old boolean derivation is gone).
  // ⛔ #14907 wave 3 (code-review P2): the single-harness alias is DELETED —
  // the connect page now renders per `leaf` (each ticked harness gets its own
  // group), and nothing reads this name any more. It is recorded here rather than
  // silently dropped because `wizardConnectTripwire.test.js` used to pin it as the
  // "leaf, no second surface state" invariant: the invariant is unchanged, its
  // subject moved to the `renderHarnessGroup(leaf)` parameter.
  // #1998 fork-aware connect: the fork choice determines what the connect step
  // shows — 'build' users see API key + SDK code; 'self' users see harness
  // picker + setup command. `wizardFork` / `isBuildFork` are derived ONCE,
  // above the step-announcement effect (review cycle 5 item 4), so the <h1>,
  // the announcement and this render all share ONE derivation.
  // #3428/#2937 (lane B3, review cycle 3 P1-A): the done step may name a
  // harness — and print a per-harness capture sentence — ONLY when the connect
  // step actually offered the chooser that sets `wizardHarness`. Two paths
  // reach step 3 without one: the 'unsure' fork answer (handleWizardFork
  // advances straight to step 3, so step 2's chooser never rendered) and the
  // capped owner/admin re-entry (capNotice replaces the chooser with the
  // mint-cap remedy). Since #14907 `wizardHarness` starts as `null` on both, a
  // harness name there would be one the branch never offered — the same defect
  // class the build fork was fixed for ("names a harness the branch never
  // offered") — and `harnessPickEstablished` is what decides whether the
  // Organization-wide MemorySources control is told which harness it acts for
  // (`wizardHarness={harnessPickEstablished ? wizardHarness : null}`). A pick is
  // ESTABLISHED when a harness was actually picked and neither arm that replaces
  // the chooser is rendering — the derivation is
  // `!isBuildFork && !capNotice && !!wizardHarness` (above).
  // ⛔ #14907 wave 3 (code-review P2): this used to say the derivation keeps the
  // DONE step from naming anything. The done step names nothing at all now
  // (DECISION 12), so that sentence described a consumer this PR deleted.
  // ⛔ #14918 review cycle 13: this used to read "only when a self fork was
  // chosen or persisted", which is the rule #14907 DELETED — the `'unsure'`
  // fork lands on the done step with `wizardFork === ''` and reaches the picker
  // through "← Go back to the setup steps", so a fork-choice term rejects a
  // real pick. The prose taught the deleted rule while the pin asserted the
  // corrected one.
  // ⛔ #14907 WAVE 3 — THE WHOLE DERIVED-REMEDY / DERIVED-CAPTURE-CLAIM BLOCK IS
  // DELETED, not reworded. It existed to keep the LAST PAGE honest while that
  // page reported the connection: `doneCaptureClaim` (a present/future/pending
  // capture sentence), `doneCaptureStatusLabel`, `doneHarnessForRemedy`,
  // `doneKeylessLeaf`, `doneCanMintFresh`, `guideCanResume`, `doneReopenClause`
  // and `doneSetupRemedy` (the "reopen Settings → Setup guide … mints a fresh
  // key" clause). DECISION 12 removed the page's reporting, and every one of
  // these had exactly one reader — that arm. Each was a DERIVATION guarding a
  // claim; with the claim gone the derivation has nothing to guard, and leaving
  // it behind is how a deleted claim gets re-asserted by the next reader.
  // The facts they guarded are not lost: the harness step now reports the
  // per-harness evidence (`harnessConnectionEvidence`) and the Settings rows
  // keep `captureStatusLabelForHarness`, both of which stay.

  // ── #14907 WAVE 3 (DECISION 13): ONE harness's blocks ────────────────────
  // The picker is a CHECKLIST (the owner: "i want that screen to allow me
  // several"), so the connect page renders this once per ticked harness, in the
  // order they were ticked. Each group carries its own numbered blocks, its own
  // status line and its own Re-check — because the evidence those report is
  // per-harness, which is the whole reason the picker could become multi-select
  // without the page telling one harness's story about another.
  //
  // ⛔ `leaf` is the GROUP's harness. Nothing in here may read the PAGE's primary
  // pick (`wizardHarness`): a group that put the first-ticked harness into its
  // prompt card, or asked the strip about it, is the "one harness inferred from
  // another" defect wearing a layout costume.
  //
  // Block numbering restarts at 1 inside each group (`blockStep` is local), so a
  // two-harness page reads 1..n, 1..m — never one run of numbers that implies the
  // blocks are a single procedure.
  function renderHarnessGroup(leaf) {
                      const displayName = harnessDisplayName(leaf)
                      // #14907: the recorder block is offered ONLY where a real
                      // recorder exists — `HARNESS_RECORDER` is that map (leaf →
                      // the harness whose recorder its install writes). It is NOT
                      // `HARNESS_SELF_INSTALL`: that list is "leaves the agent
                      // installs for you", and `codexDesktop` is the leaf where the
                      // two disagree — the human pastes its TOML, yet Codex Desktop
                      // shares `$CODEX_HOME` and its session store with the CLI, so
                      // `tortoise install codex`'s recorder files its sessions. The
                      // three teach-human leaves have no recorder at all, so a switch
                      // there would promise an install that cannot happen.
                      // #16016: the owner is the derivation, so an OAuth-FIRST
                      // leaf whose local lane is off never owns the switch, and a
                      // later recorder leaf still does.
                      const recordingCapable = Boolean(HARNESS_RECORDER[leaf])
                        && leaf === recordingBlockLeaf(wizardHarnesses, wizardLocalLaneOn)
                      // #14907: the recording switch's state. One switch, so it
                      // reads ON only when BOTH halves it writes are on — a user
                      // who left extraction off in Settings sees the switch off,
                      // and turning it on re-enables both in one PATCH.
                      // ⛔ #14918 review cycle 8: `!!(onboarding && …)` collapses
                      // "we never read the Organization's settings" into "OFF" —
                      // and `refreshOnboarding`'s FAILURE path leaves `onboarding`
                      // null with `onboardingLoading` already false, so it is a
                      // stable state, not a transient. Both server fields default
                      // ON, so the fabricated value understates collection: a user
                      // reads the switch as off and never touches it. The block is
                      // gated on the projection below and renders the honest error
                      // instead of a control it cannot know the state of.
                      const recordingStateKnown = Boolean(onboarding)
                      const wizardRecordingOn = recordingStateKnown
                        && !!onboarding.session_recording
                        && (onboarding.capture_extract !== false)
                      // #14907: the prompt MODE for `wizardPromptText`. Until a key
                      // is in hand the prompt must carry the existing KEYLESS
                      // variant (`SEPARATE_KEY_GUIDANCE`, #16016: keep the key out
                      // of chat, store it in a password manager) — passing
                      // 'included' with an empty key rendered a bare `Key: ` line.
                      const promptKeyMode = harnessKey ? wizardKeyMode : 'separate'
                      // #14907: block numbering is DERIVED from the blocks
                      // actually rendered, never hand-assembled per branch (the
                      // #3218 defect class: a numbered heading with nothing
                      // under it, or a skipped ordinal). Each `<WizardBlock
                      // step={nextBlockStep()}>` draws the next ordinal at
                      // RENDER time, so a block that is not rendered consumes
                      // no number and the sequence can neither skip nor repeat.
                      let blockStep = 0
                      const nextBlockStep = () => { blockStep += 1; return blockStep }
                      // #3232: Claude Code and Codex join Pi/Cursor in the
                      // two-block handshake (key → set up → restart/verify). They
                      // used to render ONE prompt whose tail called
                      // `tortoise_health` / `tortoise_create_point` in the same
                      // session that wrote the MCP config — before any restart
                      // could load the server. `codexDesktop` stays single-block:
                      // it is a human TOML paste with no agent-facing verify.
                      // ⛔ THE LIST IS DERIVED, NOT RETYPED (#15545 review). It
                      // used to be a literal here, so Hermes — added to every
                      // table in harnesses.js — was in none of the three
                      // `procedure` branches and reached the final keyed arm with
                      // `procedure === null`: a numbered "Set on Hermes" heading
                      // with NOTHING under it, and no way to reach the prompt this
                      // same change wrote. `HARNESS_SELF_INSTALL` is exactly "the
                      // leaves the agent installs for you", which is the set that
                      // takes the two-block handshake; `codexDesktop` and the
                      // teach-human leaves are absent from both, by construction.
                      // A harness added to the tables can no longer fall out of
                      // this page.
                      // #16016 / #16778 (Decision 2A): Codex Desktop now uses the
                      // same agent-driven 2-step OAuth-first flow as Codex CLI
                      // (retiring its raw key-bearing TOML paste block).
                      const agentDriven2Step = [...HARNESS_SELF_INSTALL, 'codexDesktop']
                      const isOAuthFirst = HARNESS_OAUTH_FIRST.includes(leaf)
                      // #2710: pills are pure display-mode toggles — they must
                      // never queue the shared create modal (it renders only in
                      // the dashboard tree, so it would pop after exit).
                      const keyModeToggleable = agentDriven2Step.includes(leaf)
                      // #16016 (PROVE round 2): ONE pills block, rendered wherever a
                      // key mode can be chosen. It used to live only in the KEYED
                      // arm, which an OAuth-FIRST leaf no longer reaches — that took
                      // the "Key separate from prompt" (password-manager) choice away
                      // from Antigravity, which the owner decision explicitly keeps.
                      const keyModePills = (
                        <div className="key-pills">
                          <button type="button" className={wizardKeyMode === 'included' ? 'active' : ''}
                            aria-pressed={wizardKeyMode === 'included'}
                            onClick={() => setWizardKeyMode('included')}>
                            <strong>Key included in prompt</strong>
                            <span>Fastest, puts the key in the prompt</span>
                          </button>
                          <button type="button" className={wizardKeyMode === 'separate' ? 'active' : ''}
                            aria-pressed={wizardKeyMode === 'separate'}
                            onClick={() => setWizardKeyMode('separate')}>
                            <strong>Key separate from prompt</strong>
                            <span>More secure, store in your password manager</span>
                          </button>
                        </div>
                      )
                      const keyRowVisible = harnessKey
                        && (wizardKeyMode === 'separate' || !keyModeToggleable)
                      const keyDisplayRow = keyRowVisible ? (
                        <div className="key-row">
                          <p className="dim small">Your API key:</p>
                          <code style={wizardKeyCodeStyle}>{harnessKey}</code>
                          <button type="button" className="btn-primary small" onClick={(e) => copyInline(e, harnessKey, 'Copy')}>Copy</button>
                        </div>
                      ) : null

                      // ── step 2 body: the harness's own connect procedure ──
                      // #3218: procedures with TWO user-visible parts render the
                      // second one as its own numbered WizardBlock (step 3)
                      // instead of a bare caption buried inside step 2 — the
                      // step count has to match the parts the user actually
                      // performs (key → set up → restart/verify, or
                      // key → connector → prompt).
                      // #2865: a key-less OAuth leaf (the two Claude connectors)
                      // renders its recipe with no credential step at all — and
                      // keeps #3218's numbered prompt block on top of it.
                      const wizardKeyless = HARNESS_OAUTH.includes(leaf)
                      let procedureTitle = `Set up ${displayName}`
                      let procedure = null
                      let procedureTailTitle = ''
                      let procedureTail = null
                      if (agentDriven2Step.includes(leaf)) {
                        // #16016 / #16778 / #16779 / #16780: OAuth-FIRST leaves
                        // compose step 1 with NO key and keyless mode — the prompt
                        // ignores both by construction.
                        if (isOAuthFirst) procedureTitle = 'Connect Tortoise over OAuth (no API key)'
                        const connectText = isOAuthFirst
                          ? wizardPromptText(leaf, 1, '', 'separate')
                          : wizardPromptText(leaf, 1, harnessKey, promptKeyMode)
                        procedure = (
                          <>
                            <p className="wizard-caption">{WIZARD_CAPTIONS.connect}</p>
                            <WizardPromptCard text={connectText} label={WIZARD_CAPTIONS.connectLabel} region={displayName}
                              onCopied={() => wizardBeacon(leaf, 'both')} />
                          </>
                        )
                        procedureTailTitle = leaf === 'codex'
                          ? 'Sign in, restart Codex, and verify'
                          : leaf === 'codexDesktop'
                            ? 'Restart Codex Desktop, sign in, and verify'
                            : `Restart ${displayName} and verify`
                        procedureTail = (
                          <>
                            <p className="wizard-caption">{WIZARD_CAPTIONS.verify}</p>
                            <WizardPromptCard text={wizardPromptText(leaf, 2, harnessKey, promptKeyMode, currentOrgId)} label={WIZARD_CAPTIONS.verifyLabel} region={displayName}
                              onCopied={() => wizardBeacon(leaf, 'prompt')} />
                          </>
                        )
                      } else if (wizardKeyless) {
                        // #2865: Claude Desktop/Web connect over OAuth. This
                        // replaces the old key recipe entirely — the old branch
                        // rendered `Authorization: Bearer <key>` plus a beta
                        // caveat that diverted users whose account lacks
                        // Anthropic's "Request headers" field, which is exactly
                        // the population #2865 exists for. The shape is lifted
                        // from the shipped chatgpt recipe (server URL → sign-in →
                        // Organization choice → Authorize) and needs NO key, so it
                        // renders for members as well as owner/admins.
                        const web = leaf === 'claude-web'
                        procedureTitle = `Add the ${displayName} connector`
                        procedure = (
                          <>
                            <p className="wizard-caption">
                              Open {web ? 'claude.ai' : 'Claude Desktop'} → Settings → Connectors → <em>Add custom connector</em>, then enter:
                            </p>
                            <ul className="wizard-fields">
                              <li>Name: <strong>Tortoise</strong></li>
                              <li>Server URL: <code>{CANONICAL_MCP_URL}</code>
                                <button type="button" className="ghost small" style={{ marginLeft: '0.5rem' }}
                                  onClick={(e) => copyInline(e, CANONICAL_MCP_URL, 'Copy URL')}>Copy URL</button>
                              </li>
                            </ul>
                            <p className="wizard-caption">
                              Leave <strong>Request headers</strong> empty — no API key is needed.
                            </p>
                            <ol className="wizard-fields">
                              <li>{web ? 'Claude' : 'Claude Desktop'} opens Tortoise&apos;s sign-in page on the first connection — sign in.</li>
                              <li>Pick the Organization you&apos;re onboarding — the page names it, or asks you to choose when your account can use more than one.</li>
                              <li>Click <strong>Authorize</strong>.</li>
                            </ol>
                            <p className="wizard-note">
                              The <code>tortoise_*</code> tools appear once you authorize. The authorization belongs to your Tortoise account — remove the Tortoise connector any time in {web ? 'claude.ai' : 'Claude Desktop'} → Settings → Connectors.{web ? ' Claude connects from Anthropic\u2019s cloud — nothing is stored on a local machine.' : ''}
                            </p>
                            {/* #15609: the PLUGIN route, added beside the connector
                                recipe above — never instead of it. On these two
                                surfaces a plugin is the only way the SKILLS can
                                arrive without a paste: the connector leaves keep no
                                local skills directory, so before the plugin the
                                three skills reached them only as URLs inside a
                                pasted prompt (wizardWorkflowsText). A plugin's
                                remote MCP server is listed under Connectors on its
                                plugin page in both Chat and Cowork, which is why
                                the note still tells the user to connect it once —
                                the plugin does not silently replace the connector.
                                The version floor is the documented one for
                                marketplace plugins in Cowork (Desktop 1.32352.0+);
                                the copy claims none for chat, where the plugin
                                arrives from the account. ⛔ Both routes stay: a build
                                with no plugin installer still follows the recipe
                                above. */}
                            <p className="wizard-note">
                              Tortoise is also installable as a plugin on claude.ai and in the Claude desktop app (Cowork plugin support needs Desktop 1.32352.0 or later): open the plugins page, add the marketplace <code>daniel-ospina/tortoise</code> and install <strong>Tortoise</strong>. The two skills arrive with it, and the Tortoise connector is then listed on the plugin&apos;s page — connect it there once. This route is additive: the connector recipe above still works, and is the path on a build with no plugin installer.
                            </p>
                          </>
                        )
                        // #3218: pasting the prompt is the SECOND half of the
                        // manual connector flow (the connector exists first) —
                        // it gets its own numbered block, on BOTH manual
                        // surfaces (Claude Web and Claude Desktop).
                        procedureTailTitle = 'Give Claude the Tortoise workflows'
                        procedureTail = (
                          <>
                            <p className="wizard-caption">{WIZARD_CAPTIONS.workflows}</p>
                            {/* #2865: composed KEY-LESS — a connector surface
                                never carries a key. */}
                            <WizardPromptCard text={wizardWorkflowsText('', 'included', currentOrgId)} label={WIZARD_CAPTIONS.workflowsLabel} region={displayName}
                              onCopied={() => wizardBeacon(leaf, 'prompt')} />
                          </>
                        )
                      }

    return (
      <>
{leaf === 'chatgpt' ? (
                            /* #9660 owner ruling (2026-10-23): ChatGPT Web is a
                               first-class journey, not a docs hand-off. Three
                               numbered blocks so the order is visible: the
                               connector is added in ChatGPT's own UI (the
                               dashboard cannot do it), the skills are
                               INSTALLED (one upload, one-time — the paste-only
                               path re-read a document every chat), and the
                               last block is the first job, which is the one
                               thing the user actually wants from connecting.
                               No key block: this leaf is key-less OAuth. */
                            <>
                              {/* #14907: the "Two minutes, all inside ChatGPT — no
                                  API key and nothing to install on this machine."
                                  headline is REMOVED (the spec bans it). The
                                  paid-plan note and the three numbered blocks
                                  stay. */}
                              <p className="wizard-note">
                                Custom connectors need a paid ChatGPT plan (<strong>Plus</strong> or higher).
                              </p>
                              <WizardBlock step={nextBlockStep()} title="Add the Tortoise connector">
                                <p className="wizard-caption">
                                  Open <code>chatgpt.com/plugins</code> → <strong>Add</strong> (top right) → <strong>Add custom MCP server</strong>, then fill in:
                                </p>
                                <ul className="wizard-fields">
                                  <li>Name: <strong>Tortoise</strong></li>
                                  <li>Connection: <strong>Server URL</strong></li>
                                  <li>Server URL: <code>{CANONICAL_MCP_URL}</code>
                                    <button type="button" className="ghost small" style={{ marginLeft: '0.5rem' }}
                                      onClick={(e) => copyInline(e, CANONICAL_MCP_URL, 'Copy URL')}>Copy URL</button>
                                  </li>
                                  <li>Authentication: <strong>OAuth</strong> (the default)</li>
                                  <li>Icon: optional — skip it</li>
                                </ul>
                                <p className="wizard-caption">
                                  Tick <strong>I understand and want to continue</strong>, then click <strong>Create as a plugin</strong>. Now open
                                  {' '}<code>chatgpt.com/settings/plugins-settings</code> → <strong>Tortoise</strong> → <strong>View details</strong> → <strong>Connect</strong>,
                                  then confirm <strong>Connect Tortoise</strong> in the dialog it opens. Sign in to Tortoise, pick the Organization
                                  you are onboarding — the page names it, or asks you to choose when your account can use more than one —
                                  then click <strong>Authorize</strong>. That Organization is the one the connector writes to.
                                </p>
                              </WizardBlock>
                              <WizardBlock step={nextBlockStep()} title="Install the Tortoise skills">
                                <p className="wizard-caption">
                                  One-time — after this they apply to every chat. Download the two files:
                                </p>
                                <ul className="wizard-fields">
                                  {SKILL_ARCHIVE_NAMES.map((name) => (
                                    <li key={name}>
                                      <a href={skillArchiveUrl(name)} download>{name}.skill</a>
                                    </li>
                                  ))}
                                </ul>
                                <p className="wizard-caption">
                                  Then open <code>chatgpt.com/skills</code> → <strong>Add</strong> → <strong>Upload from your computer</strong> and select both files together.
                                </p>
                                <p className="wizard-note">
                                  To update one later, upload that file again and choose <strong>Replace existing</strong>. Pack and taxonomy changes need no update — your agent reads those from Tortoise.
                                </p>
                              </WizardBlock>
                              <WizardBlock step={nextBlockStep()} title="Give it its first job">
                                <p className="wizard-caption">{WIZARD_CAPTIONS.workflows}</p>
                                <WizardPromptCard text={wizardPromptText('chatgpt', 1, '', 'included', currentOrgId)} label={WIZARD_CAPTIONS.workflowsLabel} region={displayName}
                                  onCopied={() => wizardBeacon(leaf, 'prompt')} />
                              </WizardBlock>
                            </>
                          ) : leaf === 'grokbot' ? (
                            <>
                              <WizardBlock step={nextBlockStep()} title="Add Tortoise to Grok Bot">
                                <p className="wizard-caption">
                                  Open <code>grok.com/connectors</code> → <strong>New Connector</strong> → <strong>Custom</strong>, then fill in:
                                </p>
                                <ul className="wizard-fields">
                                  <li>Name: <strong>Tortoise</strong></li>
                                  <li>Server URL: <code>{CANONICAL_MCP_URL}</code>
                                    <button type="button" className="ghost small" style={{ marginLeft: '0.5rem' }}
                                      onClick={(e) => copyInline(e, CANONICAL_MCP_URL, 'Copy URL')}>Copy URL</button>
                                  </li>
                                  <li>Authentication: <strong>OAuth</strong> (OAuth 2.1 with PKCE/CIMD — no API key needed)</li>
                                </ul>
                                <p className="wizard-caption">
                                  Sign in to Tortoise, pick the Organization you are onboarding, and click <strong>Authorize</strong>. Connectors apply account-wide across your Grok Bots.
                                </p>
                                <p className="wizard-note">
                                  Grok Bot supports interactive MCP Apps (<code>ui://</code>), so Tortoise decision and goal cards render alongside the <code>tortoise_*</code> tools once authorized.
                                </p>
                              </WizardBlock>
                              <WizardBlock step={nextBlockStep()} title="Give Grok Bot the Tortoise workflows">
                                <p className="wizard-caption">{WIZARD_CAPTIONS.workflows}</p>
                                <WizardPromptCard text={wizardPromptText('grokbot', 1, '', 'included', currentOrgId)} label={WIZARD_CAPTIONS.workflowsLabel} region={displayName}
                                  onCopied={() => wizardBeacon(leaf, 'prompt')} />
                              </WizardBlock>
                            </>
                          ) : wizardKeyless ? (
                            /* #2865: a key-less OAuth leaf renders NO "1 Get
                               your API key" block — its recipe needs no
                               credential, so that step would promise an action
                               that does not exist on these surfaces. #3218's
                               numbered prompt block stays: the leaf's step
                               count still matches its two parts
                               (connector → prompt). */
                            <>
                              <WizardBlock step={nextBlockStep()} title={procedureTitle}>
                                {procedure}
                              </WizardBlock>
                              {procedureTail && (
                                <WizardBlock step={nextBlockStep()} title={procedureTailTitle}>
                                  {procedureTail}
                                </WizardBlock>
                              )}
                            </>
                          ) : isOAuthFirst ? (
                            /* #16016 / #16778 / #16779 / #16780: unified OAuth-FIRST
                               3-block IA for Antigravity, Codex CLI, Codex Desktop,
                               Claude Code, Cursor, and Hermes. Block 1 connects over
                               OAuth + installs skills keyless (Decision 1A); Block 2
                               verifies the exact Organization + files first memory;
                               Block 3 is an optional local session-capture opt-in
                               carrying the single API key affordance + capture toggle. */
                            <>
                              <WizardBlock step={nextBlockStep()} title={procedureTitle}>
                                {procedure}
                                <p className="wizard-note">{OAUTH_FIRST_NOTES[leaf]}</p>
                              </WizardBlock>
                              {procedureTail && (
                                <WizardBlock step={nextBlockStep()} title={procedureTailTitle}>
                                  {procedureTail}
                                </WizardBlock>
                              )}
                              <WizardBlock step={nextBlockStep()} title="Optional: Automatic session capture">
                                <div className="toggle-row">
                                  <button
                                    type="button"
                                    className="switch"
                                    role="switch"
                                    aria-checked={wizardLocalLaneOn(leaf)}
                                    data-on={wizardLocalLaneOn(leaf) ? 'true' : 'false'}
                                    aria-label="Show local setup instructions for the Tortoise CLI and automatic session capture"
                                    onClick={() => setWizardLocalLanes((cur) => ({
                                      ...cur,
                                      [leaf]: cur[leaf]?.orgId === currentOrgId ? null : { orgId: currentOrgId },
                                    }))}
                                  />
                                  <div className="toggle-body">
                                    <p className="wizard-note">{LOCAL_CAPTURE_NOTES[leaf]}</p>
                                  </div>
                                </div>
                                {wizardLocalLaneOn(leaf) && (
                                  harnessKey ? (
                                    <>
                                      {groupOwnsKeyAffordance(leaf, keyBlockLeaf, wizardLocalLaneKeyOwner) ? (
                                        <>
                                          {keyModeToggleable && keyModePills}
                                          {keyDisplayRow}
                                          <p className="wizard-note">{KEY_VISIBILITY_NOTE}</p>
                                        </>
                                      ) : (
                                        (keyBlockLeaf ?? wizardLocalLaneKeyOwner) !== null && (
                                          <p className="dim small">
                                            This uses the same organization API key as {harnessDisplayName(keyBlockLeaf ?? wizardLocalLaneKeyOwner)} in this setup.
                                          </p>
                                        )
                                      )}
                                      <p className="wizard-caption">{WIZARD_CAPTIONS.localSetup}</p>
                                      <WizardPromptCard
                                        text={localCaptureSetupText(leaf, harnessKey, wizardKeyMode)}
                                        label={WIZARD_CAPTIONS.localSetupLabel} region={displayName}
                                        onCopied={() => wizardBeacon(leaf, 'prompt')} />
                                    </>
                                  ) : groupOwnsKeyAffordance(leaf, keyBlockLeaf, wizardLocalLaneKeyOwner) ? (
                                    wizardKeyAffordance
                                  ) : (
                                    (keyBlockLeaf ?? wizardLocalLaneKeyOwner) !== null && (
                                      <p className="dim small">
                                        This uses the same organization API key as {harnessDisplayName(keyBlockLeaf ?? wizardLocalLaneKeyOwner)} in this setup. Create or paste it once to include it here too.
                                      </p>
                                    )
                                  )
                                )}
                              </WizardBlock>
                            </>
                          ) : (
                            <>
                              <WizardBlock step={nextBlockStep()} title="Get your API key">
                                {harnessKey ? (
                                  <>
                                    <p className="wizard-caption">
                                      This key connects {displayName} to {shownOrgName || 'your Organization'}. Keep it private.
                                    </p>
                                    {keyModeToggleable && keyModePills}
                                    {keyDisplayRow}
                                    {/* #3218: the visibility window + the
                                        recovery path — the parenthetical that
                                        used to sit beside the token ("shown
                                        once") both misstated the behavior and
                                        was too long for the row. Rendered for
                                        EVERY mode, not only the separate-key
                                        row: in the default 'included' mode the
                                        key rides inside the step-2 prompt card,
                                        so a note gated on the row would leave
                                        the commonest path with no cue at all
                                        (review cycle 1, P1). */}
                                    <p className="wizard-note">{KEY_VISIBILITY_NOTE}</p>
                                  </>
                                ) : leaf === keyBlockLeaf ? (
                                  /* #2865: only an owner/admin can mint
                                     (POST /v1/team/keys is owner/admin-gated).
                                     A member on a keyed leaf keeps the paste
                                     escape they have today — never a mint CTA
                                     that would 403. #3783: the same derivation
                                     also routes an owner/admin who already has
                                     a usable durable key to the existing-key
                                     path instead of minting a second (which
                                     spends the free tier's allowance). */
                                  wizardKeyAffordance
                                ) : (
                                  <p className="dim small">
                                    Uses the same organization API key as {harnessDisplayName(keyBlockLeaf)} above. Create or paste it once to include it here too.
                                  </p>
                                )}
                              </WizardBlock>

                              {/* #14907: the instructions are NEVER gated on a
                                  key. Blocks 2 and 3 used to be wrapped in
                                  `{harnessKey && (…)}`, so for the four keyed
                                  harnesses nothing below "Get your API key"
                                  rendered unless a key was in the browser's
                                  memory — the only user who ever saw them was a
                                  first-run org creator. The keyless prompt
                                  variant already exists (SEPARATE_KEY_GUIDANCE,
                                  #16016: keep the key out of chat and store it
                                  in a password manager), and the prompt mode is
                                  derived from the key actually being in hand. */}
                              <WizardBlock step={nextBlockStep()} title={procedureTitle}>
                                {procedure}
                              </WizardBlock>
                              {/* #3218: the tail renders ONLY for the
                                  procedures that really have a third part
                                  (Pi/Cursor and #3232 Claude Code/Codex
                                  restart-and-verify; Claude Desktop/Web hand
                                  Claude the workflows). Codex Desktop stays
                                  single-block — a numbered heading with
                                  nothing under it is the #2912 defect. */}
                              {procedureTail && (
                                <WizardBlock step={nextBlockStep()} title={procedureTailTitle}>
                                  {procedureTail}
                                </WizardBlock>
                              )}
                            </>
                          )}
                          {/* #14907 BLOCK 4 — the recording decision, moved
                              here from the data-sources page (the wizard is
                              where recording is first decided; the pages
                              after this one are the ADDITIONAL sources).
                              ONE switch, default ON, and it writes
                              `session_recording` AND `capture_extract` in a
                              single PATCH: a captured session that is not
                              extracted is not "into memory", so two
                              switches here would ask the same question
                              twice. Shown only where a recorder exists.
                              ⛔ RENDERED OUTSIDE the arm chain above, on
                              purpose: it is the SAME decision for every leaf
                              whose install writes a recorder, and an
                              arm-local copy was reachable only from the
                              final `else` branch — which left the
                              `codexDesktop` leaf (its install IS the codex
                              recorder) with no switch anywhere in onboarding.
                              The gate is `HARNESS_RECORDER`, so a new
                              recording-capable leaf is one entry. */}
                          {/* #14918 review cycle 8: same ordinal on both arms, so the
                              numbering does not skip when the projection arrives. */}
                          {/* ⛔ #14918 review cycle 11: `!recordingStateKnown` is
                              "not read yet" as well as "read failed" —
                              `onboarding` starts null with `onboardingLoading`
                              true, and the failure path is the one where
                              `onboardingLoading` has already gone false. Without
                              the `!onboardingLoading` arm, a user who picks a
                              harness before the mount GET resolves sees a red
                              "Couldn't load … refresh to try again" on a
                              perfectly healthy page (and the connect step is
                              where a resume lands, so this is the first thing
                              they see). While it is loading, the block renders
                              NOTHING for its arm — a loading line would be a
                              second claim this page cannot support. */}
                          {recordingCapable && !recordingStateKnown && !onboardingLoading && (
                            <WizardBlock step={nextBlockStep()} title="Extract agent sessions into memory">
                              <p className="error" role="alert">
                                Couldn&apos;t load your Organization&apos;s capture settings — refresh to try again.
                              </p>
                            </WizardBlock>
                          )}
                          {recordingCapable && recordingStateKnown && (
                            <WizardBlock step={nextBlockStep()} title="Extract agent sessions into memory">
                              <div className="toggle-row">
                                <button
                                  type="button"
                                  className="switch"
                                  role="switch"
                                  aria-checked={wizardRecordingOn}
                                  data-on={wizardRecordingOn ? 'true' : 'false'}
                                  aria-label="Extract agent sessions into memory"
                                  onClick={() => toggleSessionRecordingAndExtract(!wizardRecordingOn)}
                                  disabled={memoryBusy === 'sessions'}
                                  aria-busy={memoryBusy === 'sessions'}
                                />
                                <div className="toggle-body">
                                  {memoryBusy === 'sessions' && <p className="dim small"><InlineSpinner /></p>}
                                  {/* ⛔ #14907 open P1, applied at #14918 cycle 16: this
                                      paragraph asserted filing as a PRESENT FACT ("Tortoise
                                      files the sessions …"), which the same page
                                      contradicts two blocks above — for `claude`, `codex`
                                      and `cursor` the setup prompt says filing is OFF
                                      until `export TORTOISE_CAPTURE=1`
                                      (`harnesses.js` HARNESS_CAPTURE_REQUIRES_OPT_IN), and
                                      nothing is filed for ANY leaf until the recorder in
                                      blocks 2/3 is installed. It describes the SETTING
                                      now, and names the extra opt-in only for the leaves
                                      that need it — a claim the page can support. */}
                                  <p>
                                    When on, sessions this machine records are filed to your
                                    Organization and extracted into memory. Hooks record future
                                    sessions only; past chats are not imported automatically.
                                    {HARNESS_CAPTURE_REQUIRES_OPT_IN[HARNESS_RECORDER[leaf]] && (
                                      <> For {displayName} that also requires{' '}
                                        <code>export TORTOISE_CAPTURE=1</code> on this machine.</>
                                    )}
                                  </p>
                                  <p>
                                    This is the Organization-wide setting, not a per-machine switch.
                                    Turning it off stops session recording and extraction for every
                                    machine and member in this Organization. It also reads off whenever
                                    either half is off, so an Organization that stores sessions
                                    without extracting them shows off here too.
                                  </p>
                                  {/* GAP-7 (moved here by #14907): the
                                      disclosure is product transparency, not
                                      a consent gate — it states what is
                                      recorded and where to view/delete it.
                                      It used to sit on the data-sources
                                      page, above sources this switch has
                                      nothing to do with. */}
                                  <p className="dim small integration-disclosure">
                                    Captured sessions are filed to your Organization&apos;s graph. View or delete them anytime in
                                    Knowledge → Sources → Captured sessions.
                                  </p>
                                  {memoryErrors.sessions && <p className="error" role="alert">{memoryErrors.sessions}</p>}
                                </div>
                              </div>
                            </WizardBlock>
                          )}

                          {/* #14907 wave 3 (DECISION 12): the live per-harness
                              connection line. It reads `harnessConnectionEvidence(
                              onboarding, leaf)` — the SERVER-observed edge, never a
                              click — and it is scoped to the GROUP (one line per
                              ticked harness), so it exists only for a leaf the user
                              picked.
                              ⛔ code-review P2: the rationale that used to sit here
                              described the deleted Organization-wide line (a
                              `serverHarnessConnected` source, a 5 s poll, and a
                              region deliberately OUTSIDE the picker gate). None of
                              that is true now. The property that DOES survive, and
                              is what the `role="status"` region is for: the region
                              mounts with its "not seen" line at TICK time (a group
                              exists from the first tick), so evidence landing later
                              — the refresh below replaces `onboarding` — is an
                              UPDATE to a mounted region and is announced. A tick
                              that happens before the projection is read mounts
                              nothing: `{onboarding && …}` refuses to state a
                              connection fact we have not read. */}
        {/* the status strip: per-harness, so it lives INSIDE the group.
            ⛔ AND IT RENDERS ONLY FOR A LEAF THE PRODUCT CAN OBSERVE
            (`HARNESS_RECORDER`) — the same population the advance warning is
            scoped to. For the three teach-human leaves (Claude Desktop, Claude
            Web, ChatGPT) `harnessConnectionEvidence` is false by construction
            (no recorder seam; their OAuth attribution is the next wave), so a
            line here would print "We haven't seen Claude Web call Tortoise yet"
            to EVERY working connector, permanently — an absence the projection
            cannot express, beside a Re-check that re-reads a key nothing ever
            writes. Silence invents no observation, so that is the arm. The
            wording (and why "just called" is the owner's copy over a PAST
            observation) lives in `connectionObservation.js`. */}
        {onboarding && canObserveHarness(leaf, wizardLocalLaneOn) && (
                                <div className="harness-connect-status">
                                  <div role="status" aria-busy={wizardConnectBusy}>
                                    <p className="wizard-caption">
                                      {harnessConnectionEvidence(onboarding, leaf)
                                        ? harnessSeenLine(displayName)
                                        : harnessNotSeenLine(displayName)}
                                    </p>
                                  </div>
                                  <button type="button" className="ghost small"
                                    onClick={wizardRecheckConnection} disabled={wizardConnectBusy}
                                    aria-busy={wizardConnectBusy}>
                                    {wizardConnectBusy && <InlineSpinner />}
                                    {wizardConnectBusy ? 'Checking…' : 'Re-check connection'}
                                  </button>
                                </div>
        )}
      </>
    )
  }


  // #2710: the wizard's paste escape (shared verbatim with the member/capped
  // branch below — same markup, same validation, no copy or IA change). The
  // connect step exposes it behind "Paste a saved key" (#16016)
  // for owner/admins who hold a durable key whose plaintext they still have;
  // wizardMintDurableKey's 402 cap remedy also opens it.
  //
  // #15764 (#14907 wave 3 residual): `keyBlockLeaf` ensures `wizardKeyAffordance`
  // (and therefore `#wizard-paste-row`) renders in at most ONE keyed harness
  // group even under multi-select, so `id="wizard-paste-row"` and its
  // `aria-controls` target are always unique in the document.
  const wizardPasteRow = (
    <>
      <div id="wizard-paste-row" style={{ marginTop: '0.75rem', display: 'flex', gap: '0.5rem', alignItems: 'center' }}>
        <input type="password" aria-label="Paste an API key" placeholder="Paste an API key (tt_…)"
          value={wizardDurablePaste}
          onChange={(e) => { setWizardDurablePaste(e.target.value); setWizardDurableError('') }}
          onKeyDown={(e) => { if (e.key === 'Enter' && wizardDurablePaste.trim()) { e.preventDefault(); e.currentTarget.parentElement.querySelector('[data-paste-use]')?.click() } }}
          style={{ flex: 1, minWidth: 0, padding: '0.5rem 0.65rem', background: 'var(--surface,#0d1a2d)', border: '1px solid var(--border,#1e293b)', borderRadius: 8, fontSize: 13, color: 'inherit' }} />
        <button data-paste-use type="button" className="ghost" disabled={!wizardDurablePaste.trim()}
          onClick={() => {
            const pasted = wizardDurablePaste.trim()
            if (!pasted) return
            if (!/^tt_/.test(pasted)) {
              setWizardDurableError('That does not look like a Tortoise API key (tt_…). Paste the full key from the API Keys tab.')
              return
            }
            const check = durableConnectKey('', pasted, keys)
            if (check.source === 'unknown') {
              // #4353: the owner arm names a create, which 402s at the cap for
              // the same reason the other three rejections do — so it carries
              // the same clause. The member arm routes to the owner/admin, the
              // actor who sees the corrected at-cap remedy on the key surfaces.
              setWizardDurableError(`That key does not match any key in this organization. ${isOwnerAdmin ? 'Paste a key from this organization\'s API Keys tab, or create one here.' + capRevokeFirstClause(team, keys) : 'Paste a key from this organization\'s API Keys tab, or ask an owner or admin to create one.'}`)
              return
            }
            if (check.source === 'bootstrap') {
              setWizardDurableError(`That key can\'t be used — it was created for a login session and stops working after 24 hours. ${isOwnerAdmin ? 'Create a new key in the API Keys tab.' + capRevokeFirstClause(team, keys) : 'Ask an owner or admin to create a new key for you.'}`)
              return
            }
            if (check.source === 'expiring') {
              setWizardDurableError(`It expires, and a key embedded in an agent must never expire. ${isOwnerAdmin ? 'Rotate it in the API Keys tab and paste the replacement, or create a new key with No expiration.' + capRevokeFirstClause(team, keys) : 'Ask an owner or admin to create or rotate a key for you.'}`)
              return
            }
            if (check.source === 'revoked' || check.source === 'disabled') {
              setWizardDurableError(`That key can't be used — it is revoked or disabled. ${isOwnerAdmin ? 'Create or rotate a key in the API Keys tab and paste the new one.' + capRevokeFirstClause(team, keys) : 'Ask an owner or admin to create or rotate a key for you.'}`)
              return
            }
            // #8228: FAIL-CLOSED NET. The four arms above cover every dead-row
            // cause the shared row-aliveness atom (`rowDeadReason`,
            // sessionKey.js) knows TODAY; an arm added to that atom later
            // arrives here as its own source, with no copy of its own. Falling
            // through would store a row the atom calls DEAD into
            // `wizardDurableKey` — which is the harness snippet's key source
            // (`harnessKey = wizardDurableKey || durableConnect.key`, below) —
            // so a new atom arm would embed a dead key and never raise an error.
            // Refusing anything that is not `'durable'` makes the drift
            // direction closed by construction rather than by remembering to
            // add a fifth branch. The remedy names create/rotate, so it carries
            // the at-cap clause for the same reason the four above do (#4353).
            if (check.source !== 'durable' || !check.key) {
              setWizardDurableError(`That key can't be used — it is no longer active in this organization. ${isOwnerAdmin ? 'Create or rotate a key in the API Keys tab and paste the new one.' + capRevokeFirstClause(team, keys) : 'Ask an owner or admin to create or rotate a key for you.'}`)
              return
            }
            setWizardDurableKey(pasted)
            setWizardDurablePaste('')
          }}>Use this key</button>
      </div>
      {wizardDurableError && (
        <p className="error" role="alert" style={{ margin: '0.6rem 0 0', fontSize: 13 }}>{wizardDurableError}</p>
      )}
    </>
  )

  // #2711: a shown-once key token is an unbreakable `tt_…` string. One shared
  // `.key-row` style carries every raw-key row (the step-1 key block for each
  // leaf except Codex Desktop, whose key lives in the config block) so the row
  // can shrink and the token can break
  // — without `minWidth: 0` the flex item's min-content width is the whole
  // token and the Copy button is pushed off-screen at 390px.
  const wizardKeyCodeStyle = { flex: 1, minWidth: 0, overflowWrap: 'anywhere', wordBreak: 'break-all', padding: '0.4rem 0.6rem', background: 'var(--surface,#0d1a2d)', border: '1px solid var(--border,#1e293b)', borderRadius: 6, fontSize: 13 }

  // #2710: the connect step's no-key affordance. The copy already promised
  // "Create an API key to see the setup prompt." but shipped no button, so an
  // owner/admin with no in-memory key hit a dead end (the prompt cards are
  // key-gated). The mint rides wizardMintDurableKey — the same silent,
  // Never-expiring mint the build fork uses (mintKey with NO expires_in → the
  // key never expires, matching the step's own hint and the Never-only embed
  // contract #2426 decision 2). The paste row covers "I already have one".
  // #2865: the mint is owner/admin-only (POST /v1/team/keys is
  // _require_owner_admin), so members get the paste row alone — their keyed-leaf
  // no-key branch never offers a button that would 403.
  const showCapRecovery = Boolean(keysTabCapNotice) && !isBuildFork
  const wizardNoKeyAffordance = showCapRecovery ? (
    <>
      <p className="dim">{keysTabCapNotice}</p>
      {wizardPasteRow}
    </>
  ) : (
    <>
      <p className="dim small">{isBuildFork
        ? 'Create an API key to call the SDK from your application.'
        : 'Create an API key to include it in the setup prompt.'}</p>
      <div style={{ display: 'flex', gap: '0.5rem', alignItems: 'center', flexWrap: 'wrap', marginTop: '0.5rem' }}>
        <button type="button" className="btn-primary small" onClick={wizardMintDurableKey} disabled={wizardDurableBusy} aria-busy={wizardDurableBusy}>
          {wizardDurableBusy && <InlineSpinner />}
          {wizardDurableBusy ? 'Creating…' : 'Create an API key'}
        </button>
        <button type="button" className="ghost small" aria-expanded={wizardShowPaste}
          aria-controls={wizardShowPaste ? 'wizard-paste-row' : undefined}
          onClick={() => setWizardShowPaste((v) => !v)}>
          Paste a saved key
        </button>
      </div>
      {wizardShowPaste && wizardPasteRow}
      {/* #2710 (code-review P1): wizardDurableError is rendered inside
          wizardPasteRow, but only the 402 cap opens the disclosure — a
          suspension 403, a transport failure, or the #2326 team-switch guard
          would otherwise be INVISIBLE next to the new mint CTA (the button just
          flips back from "Creating…"). Render it here while the row is hidden
          so there is exactly one alert. */}
      {!wizardShowPaste && wizardDurableError && (
        <p className="error" role="alert" style={{ margin: '0.6rem 0 0', fontSize: 13 }}>{wizardDurableError}</p>
      )}
    </>
  )

  // #3783: the connect step's EXISTING-key affordance. `connectKeyGate` returns
  // mode 'existing' when a usable durable row exists but its plaintext is not
  // in this browser (keys are shown once). The step used to fall straight
  // through to the mint CTA here, so an organization provisioned with a key at
  // creation (created_via 'provisioned', name null) had a SECOND key minted at
  // connect — burning the free tier's 2-key allowance on a key the user never
  // chose to create — while the Overview banner read the same 'rows-durable'
  // source and said an existing key was usable. Route to the existing key
  // (rotating replaces it in place, without growing the count) and demote the
  // fresh mint to an explicit choice whose cost is named. Owner/admin only
  // (POST /v1/team/keys is _require_owner_admin); members keep the paste row.
  const wizardExistingKeyAffordance = (
    <>
      <p className="dim small">
        Your organization already has an API key
        {connectGate.existing && connectGate.existing.key_prefix
          ? <> (<code>{connectGate.existing.key_prefix}</code>, created {fmtDateShort(connectGate.existing.created_at)})</>
          : null}. Keys are only displayed when created, so paste your saved key from your password manager or manage keys in API Keys.
      </p>
      <div style={{ display: 'flex', gap: '0.5rem', alignItems: 'center', flexWrap: 'wrap', marginTop: '0.5rem' }}>
        {/* Every connect-step exit clears the in-memory plaintext + cap state
            (pinned by wizardConnectTripwire #3218/#3428) and lands on the tab
            where the existing key can be rotated. */}
        <button type="button" className="btn-primary small"
          onClick={() => { setWelcomeMode(false); setWizardDurableKey(''); setWizardDurablePaste(''); setWizardDurableError(''); setWizardDurableCapped(false); setWizardShowPaste(false); setTab('keys') }}>
          Use an existing key →
        </button>
        {!showCapRecovery && (
          <>
            <button type="button" className="ghost small" aria-expanded={wizardShowPaste}
              aria-controls={wizardShowPaste ? 'wizard-paste-row' : undefined}
              onClick={() => setWizardShowPaste((v) => !v)}>
              Paste a saved key
            </button>
            <button type="button" className="ghost small" onClick={wizardMintDurableKey} disabled={wizardDurableBusy} aria-busy={wizardDurableBusy}>
              {wizardDurableBusy && <InlineSpinner />}
              {wizardDurableBusy ? 'Creating…' : 'Create a new key instead'}
            </button>
          </>
        )}
      </div>
      {showCapRecovery ? (
        <p className="dim">{keysTabCapNotice}</p>
      ) : (
        <p className="wizard-note">{existingKeyNoteFrom(team, keys)}</p>
      )}
      {(showCapRecovery || wizardShowPaste) && wizardPasteRow}
      {!showCapRecovery && !wizardShowPaste && wizardDurableError && (
        <p className="error" role="alert" style={{ margin: '0.6rem 0 0', fontSize: 13 }}>{wizardDurableError}</p>
      )}
    </>
  )

  // #3783 (review P2): the 'loading' mode offers NEITHER the mint nor the
  // paste row — the rows GET has not landed, so "no key" is not a resolved
  // answer and a mint CTA could burn a slot while an unloaded row already
  // exists. The gate re-renders the moment `keysLoaded` flips.
  const wizardLoadingKeyAffordance = (
    <p className="dim small" role="status" aria-live="polite"><InlineSpinner />Checking your organization&apos;s API keys…</p>
  )

  // #3783 (review P2 — the dead end this closes): the wait state above had no
  // exit. `keysLoaded` flips on SUCCESS only, so a FAILED (or hanging) keys read
  // left the connect step waiting forever: the mint was correctly withheld, but
  // nothing replaced it, and the only recovery was a full page reload. An
  // unresolved read is still NOT "no key" (offering a mint there re-opens the
  // slot burn #3783 fixed), so this state keeps the mint withheld and adds the
  // one honest action — retry the read in place. A failed read is ACTIONABLE,
  // never a terminal wait.
  const wizardKeysUnavailableKeyAffordance = (
    <>
      <p className="dim small" role="status">
        {keysLoadError
          ? `We couldn’t check your organization’s API keys — ${keysLoadError}`
          : 'We still can’t see your organization’s API keys.'}
      </p>
      <div style={{ display: 'flex', gap: '0.5rem', alignItems: 'center', flexWrap: 'wrap', marginTop: '0.5rem' }}>
        <button type="button" className="btn-primary small" onClick={wizardRetryKeysLoad}>
          Try again
        </button>
      </div>
      <p className="wizard-note">
        We don&apos;t create a key until we can read the keys your organization already has — creating
        one now could spend a plan slot on a key you already hold.
      </p>
    </>
  )

  // #3783: ONE role- and source-aware derivation for every keyed leaf, so the
  // source-aware branch cannot drift between the shared, Codex Desktop and
  // build-fork arms. Minting is offered ONLY when `connectGate.mode === 'mint'`
  // (no usable key exists at all); 'existing' routes to the reuse path above;
  // an unresolved read ('error', or a 'loading' that has exceeded the wait
  // bound) shows the retryable state and NO mint; a read still in flight shows
  // the wait state, also with no action.
  const wizardKeyAffordance = connectGate.mode === 'error'
    || (connectGate.mode === 'loading' && keysLoadSlow)
    ? wizardKeysUnavailableKeyAffordance
    : connectGate.mode === 'loading'
      ? wizardLoadingKeyAffordance
      : isOwnerAdmin
        ? (connectGate.mode === 'existing' ? wizardExistingKeyAffordance : wizardNoKeyAffordance)
        : wizardPasteRow

  // #3513: the MemorySources prop bundle is built ONCE and spread at the TWO
  // LIVE mounts (Settings → Memory sources and the wizard's Data-sources step),
  // so those cannot drift into partially-installed states. The dead
  // LEGACY_WIZARD_ARCHIVED rollback block is NOT a spread site: it renders its
  // own deliberate INLINE subset (it omits `onToggleCaptureExtract`), so the
  // shared bundle does not cover it. The `order` prop is explicit (the pinned
  // ship order) — the component must not rely on the inventory array literal's
  // incidental order.
  //
  // `wizardHarness: null` is the SETTINGS default, and it is the value the
  // Settings bundle RESOLVES. The wizard mount still passes the pick
  // (`harnessPickEstablished ? wizardHarness : null`) but nothing on that mount
  // READS it — the harness rows left the wizard for the harness page, so
  // `HarnessStatusCard` (the prop's only reader) now renders Settings-only,
  // behind `surface !== DEMAND_SURFACE_WIZARD`.
  //
  // ⛔ #14918 review cycles 13-14: this paragraph has now been wrong in BOTH
  // directions. It first said "the wizard is the one mount that knows it" (true
  // of the VALUE, false of the READ); the cycle-13 fix then said the Settings
  // null was "the value EVERY live mount resolves", and its own inline comment
  // said "no live mount PASSES a non-null value" — both false, because the
  // wizard mount does pass one. The true statement is the narrow one: the value
  // is computed there and consumed nowhere. The prop is kept (deleting it moves
  // the world-projection census and its generated snapshot for no behavioural
  // gain); the archived legacy wizard block is the only other pass and is dead.
  const currentOrgOnboarding =
    onboarding && (!currentOrgId || onboardingOrgId === currentOrgId) ? onboarding : null
  const memorySourcesProps = {
    state: onboarding,
    loading: onboardingLoading,
    wizardHarness: null,  // Settings default; the wizard passes the pick, nothing there READS it (#14918 c14)
    github: wizardGithub,
    issuesWantOn,
    docsWantOn,
    indexJob,
    docsJob,
    indexBusy,
    docsBusy,
    memoryBusy,
    memoryErrors,
    onToggleIssues: toggleIssues,
    onToggleDocs: toggleDocs,
    onToggleSessions: toggleSessionRecording,
    onToggleCaptureExtract: toggleCaptureExtract,
    onToggleAutoInject: toggleAutoInject,
    isOwnerAdmin,
    onConnectGithub: wizardConnectGithub,
    onIndexDocs: indexDocs,
    onReindexGithub: reindexGithub,
    reposList,
    reposLoaded,
    reposLoadFailed,
    branchLists,
    graphs,
    onRepoRoutingChange: updateGithubRepoRouting,
    docsScope,
    issuesScope,
    issueAnalysis,
    issueAnalysisChoice,
    onIssueAnalysisChange: handleIssueAnalysisChange,
    onDocsScopeChange: handleDocsScopeChange,
    onIssuesScopeChange: handleIssuesScopeChange,
    onLoadBranches: loadBranches,
    order: DATA_SOURCES_ORDER,
    // #3514 / #15900: the coming-soon click's request seam + selected Organization.
    recordDemandClick,
    demandOrgId: currentOrgId,
    demandOrgName: currentOrgName,
    demandMemberId: sessionMetaRef.current?.id || '',
    demandSession,
    loadDemandHistory,
    // #3513 §2 + #3514: the SETTINGS surface default. The shared bundle IS the
    // Settings mount (the one that carries the collapsed manual-install
    // disclosure); the wizard mount overrides it with `DEMAND_SURFACE_WIZARD`
    // — the one mount that must never carry the recipe. ONE prop, TWO readers:
    // the manual-install recipe gate AND the coming-soon request body's
    // `surface` field, so a click is attributed to the screen it came from.
    // Declared ONCE here — a second `surface` key in this literal would win
    // silently and make this line dead (#8975 review).
    surface: DEMAND_SURFACE_SETTINGS,
  }

  if (welcomeMode && authed) {
    // #2323 (Option B): name-first first-run — the welcome card renders the
    // W1 wizard, never the key. There is NO mount provisioning (#1566's
    // mount-time provision + ready-card reveal are deleted): the provisioning
    // spinner + inline error below wrap ONLY the org-create step submit, and
    // the provisioned plaintext is held in-memory (welcomeKey) and shown
    // exactly once at the CONNECT step. Teamless first-timers land here from
    // the session gate; org-holding accounts only via re-entry/resume (the
    // read-only steps below).
    return (
      <div className="app">
        <header>
          <div className="logo">Tortoise</div>
          <nav />
          {/* #1906 (code-review P1): disabled while provisioning OR on the
              terminal error/claim cards — exiting fires finishWelcomeLoads
              against nothing (no orgIdRef pin → loadAll 403 → 'API Keys 0'
              + a false error banner until reload). The spinner window is
              transient; the error/claim cards' own CTAs (Try again / Go
              claim my team) own the recovery.
              ⛔ #14907 wave 3 (code-review P1): this is now the ONLY exit a
              user can reach from the last page (DECISION 12 replaced the
              done page's two buttons with the header's), and `wizardComplete`
              — the one place `wizardDone` is set — is reachable only from the
              LEGACY_WIZARD_ARCHIVED block (flag `false`). Without this line a
              user who finished via "Continue anyway" and left here kept
              `wizardDone` false, so Overview re-invited them to step 0 with
              "Continue setting up <org>" right after they finished. Gated on
              the LAST step: leaving from an earlier step still leaves the
              re-entry card up, which is the invitation it exists to make. */}
          <button
            className="ghost small"
            disabled={welcomeProvisioning || welcomeProvisionError || !welcomeHasOrg}
            onClick={() => { if (wizardStep >= 4) setWizardDone(true); window.history.replaceState({}, '', currentRouteHash()); setWelcomeMode(false); setWizardDurableKey(''); setWizardDurablePaste(''); setWizardDurableError(''); setWizardDurableCapped(false); setWizardShowPaste(false); setWizardPaused(false); setKeyModalOpen(false); setKeyModalStage('form'); if (wizardStep >= 2) setWelcomeKey(''); finishWelcomeLoads() }}
          >
            Open my dashboard →
          </button>
        </header>
        <main>
          <div className="welcome-card" style={{ maxWidth: 560, margin: '0 auto', padding: '1rem 0' }}>
            {welcomeProvisioning ? (
              <OrganizationLoading />
            ) : welcomeProvisionError ? (
              <>
                <h1 style={{ fontFamily: 'var(--serif, Georgia, serif)', fontWeight: 400, marginBottom: '0.5rem' }}>
                  We couldn't finish setting up your organization
                </h1>
                <p className="error" role="alert">{welcomeProvisionError}</p>
                <div style={{ display: 'flex', flexDirection: 'column', gap: '0.75rem' }}>
                  {/anonymous organization waiting/.test(welcomeProvisionError) ? (
                    // #1566 (code-review P2): the claim-guard must not
                    // dead-end — the claim card is the escape.
                    <a className="btn-primary" href="https://app.premiselabs.co/?claim=1">Go claim my organization →</a>
                  ) : (
                    <button className="btn-primary" onClick={() => window.location.reload()}>Try again</button>
                  )}
                  <p className="dim">Still stuck? Contact <a href="mailto:hello@premiselabs.co">hello@premiselabs.co</a>.</p>
                </div>
              </>
            ) : wizardAttributionActive ? (
              <WizardAttribution
                key={wizardAttributionOrgId}
                orgId={wizardAttributionOrgId}
                orgName={welcomeHasOrg && shownOrgName ? shownOrgName : ''}
                onDone={(status, submittedOrgId) => {
                  if (!submittedOrgId || submittedOrgId !== orgIdRef.current) return
                  const nav = wizardAttributionNavigationRef.current
                  if (!nav.inWelcome || nav.orgId !== submittedOrgId) return
                  if (nav.step !== 0 && nav.step !== 1) return
                  markWizardAttributionTerminal(submittedOrgId, status)
                  setWizardStep(1)
                }}
              />
            ) : wizardAttributionWaiting ? (
              <div className="wizard" ref={wizardCardRef} tabIndex={-1} aria-busy="true">
                <InlineSpinner />
                <span className="sr-only" role="status" aria-live="polite">Loading</span>
              </div>
            ) : (
              <>
                {/* #2912: the header names the STAGE ("Connect your agent"),
                    not the org's status ("<org> is set up") — the old heading was
                    a receipt for step 0 sitting above every later step, so it
                    said nothing about what the user was doing. The org stays
                    visible as a small eyebrow, and the step's own sub moves up
                    here so the card body starts at the controls. */}
                <div className="welcome-head">
                  {welcomeHasOrg && shownOrgName && (
                    <p className="welcome-eyebrow">{shownOrgName}</p>
                  )}
                  <h1 className="welcome-title">
                    {wizardStageLabel(wizardStep, { hasOrg: welcomeHasOrg, paused: effectivelyPaused, connected: serverHarnessConnected, buildFork: isBuildFork })}
                  </h1>
                  {(() => {
                    // Step 0 on an org-holding account is a read-only summary
                    // whose body already says "You're set up in <org>…" — a
                    // second line here would repeat it.
                    // ⛔ #14907 wave 3 (code-review P2): the OTHER reason this used
                    // to give — "step 4 without an observed connection: its <h1>
                    // already names the state (`wizardStageLabel`'s not-connected
                    // arm) and the body carries the recovery" — is deleted with
                    // that arm. The success screen's lede is its ONE line and is
                    // suppressed only on the build fork (`wizardStepSub(4, {
                    // buildFork: true }) === null`, pinned in wizardFlow.test.js).
                    // Review cycle 1 P1-1: keying this on
                    // `effectivelyPaused` left the DIRECT Continue path
                    // (`wizardPaused` false) rendering a lede beneath a
                    // contradicting <h1> — the #2364/#2912 heading-vs-body
                    // contradiction. It is keyed on the same derived flag the
                    // <h1> uses.
                    //
                    // #3725: the arm is now the pure `wizardStepSub` helper
                    // (wizardFlow.js, unit-tested) — the build fork's step 3
                    // carries a connection but never hands over to an agent, so
                    // its lede is suppressed rather than contradicting its own
                    // "Keep calling the SDK from your app." body.
                    const headSub = wizardStepSub(wizardStep, { hasOrg: welcomeHasOrg, connected: serverHarnessConnected, buildFork: isBuildFork })
                    if (headSub === null) return null
                    // #2912 (review cycle 2): WIZARD_STEPS[2].sub is the harness
                    // pick's copy, but step 2 has THREE bodies — only the
                    // owner/self branch is a harness pick.
                    if (wizardStep === 2) {
                      // #2912 (review cycle 4 P1): the role/cap check runs FIRST.
                      // A member of a build-fork org gets the SDK-lede body
                      // ("Only owners and admins can create API keys"), so
                      // promising them a key here reproduced the exact defect
                      // class #2912 was filed for.
                      // PR-gate follow-up: the member/capped copy is ALSO
                      // fork-aware — the build-fork member body offers no paste
                      // affordance at all (its only actions are "ask an owner or
                      // admin" and "Manage API keys →"), so the self-fork line
                      // would instruct an action that branch does not offer.
                      // PR-gate follow-up 2: capNotice is set ONLY by an
                      // owner/admin mint, so the capped arm must not tell the
                      // user to ask an owner — they are the owner. The build
                      // fork has no paste escape, so its honest action is
                      // freeing a slot in the API Keys tab.
                      // PR-gate follow-up 3: a build-fork user who ALREADY holds a
                      // key sees that key + the curl in the body, so any key-getting
                      // copy contradicts the card. This is the first arm: the key
                      // state is a fact, the role/fork branches are about who can
                      // mint one.
                      if (isBuildFork && harnessKey) {
                        return <p className="welcome-lede">Copy your key and call the Tortoise SDK from your app.</p>
                      }
                      // #2865: the two Claude connector leaves are key-less OAuth
                      // (HARNESS_OAUTH), so every key-centric arm below would
                      // promise a credential their surface never asks for. The
                      // build fork keeps its own SDK body (no chooser renders
                      // there), so this arm is scoped to the connector step.
                      // ⛔ #14907 wave 3 (code-review P2): the test is the WHOLE
                      // selection, not the primary pick. With Claude Web ticked
                      // first and Cursor second this lede told the user "no API key
                      // is needed" above a group that opens with "Get your API
                      // key" — the heading-vs-body contradiction class #2912/#3725
                      // exist to prevent.
                      // #16016: two sentences, chosen from the WHOLE set. The
                      // connector sentence only for the unconditionally key-less
                      // leaves; an OAuth-FIRST leaf is NOT a connector (owner
                      // decision 2026-12-13), so it gets its own sentence. A
                      // mixed selection where SOME leaf needs a key falls through
                      // to the key-centric arms below — the same rule the advance
                      // label reads through `allKeyless`.
                      if (!isBuildFork && allOauthConnectors) {
                        return <p className="welcome-lede">{WIZARD_LEDE.oauthConnector}</p>
                      }
                      if (!isBuildFork && allKeyless) {
                        return <p className="welcome-lede">{WIZARD_LEDE.oauthFirst}</p>
                      }
                      if (!isOwnerAdmin) {
                        return <p className="welcome-lede">{isBuildFork
                          ? 'Ask an owner or admin for an API key, then call the Tortoise SDK.'
                          : 'Paste an API key to connect your agent.'}</p>
                      }
                      // #2940: keyed on `capNotice` ALONE this arm was skipped on
                      // the reachable build-fork cap path — the 402 mint handler
                      // sets the wizard's own `wizardDurableCapped` and never sets
                      // `capNotice` — so
                      // the lede below rendered "Create an API key and call the
                      // Tortoise SDK from your app." directly above the body's
                      // role="alert" reporting that the plan's key limit was
                      // reached.
                      // `!harnessKey` guards BOTH halves, because neither signal
                      // is cleared by a successful paste — `capNotice` is raised
                      // by the Keys-tab create/rotate 402 as well, and
                      // `wizardDurableCapped` by this step's own mint 402 — so an
                      // unguarded arm told a user who had just pasted a key to
                      // paste one. A key in hand ends the cap arm.
                      // The role arm above has already run, so a member never
                      // reaches this branch.
                      if ((capNotice || wizardDurableCapped) && !harnessKey) {
                        return <p className="welcome-lede">{isBuildFork
                          ? 'Free a key slot in the API Keys tab, then call the Tortoise SDK.'
                          : 'Paste an API key to connect your agent.'}</p>
                      }
                      // #2940 (review P2): with a key in hand AND `capNotice` set
                      // (Keys-tab 402, re-entered through the header Setup
                      // button) the body renders the cap notice and the paste row
                      // and no chooser at all, so falling through would put
                      // wizardStepSub's "Pick which harness to connect." over a
                      // body that offers no pick. Suppress the lede; the body's
                      // own cap notice carries the state.
                      if (capNotice && harnessKey) return null
                      if (isBuildFork) return <p className="welcome-lede">Create an API key and call the Tortoise SDK from your app.</p>
                    }
                    return <p className="welcome-lede">{headSub}</p>
                  })()}
                </div>
                <span className="sr-only" role="status" aria-live="polite">
                  {welcomeProvisioning ? 'Creating your organization' : (welcomeHasOrg && shownOrgName ? `${shownOrgName} is set up` : '')}
                </span>
                {/* #1997 (W1): the 5 HUMAN steps (epic plan P1) — org-create/join
                    → fork card → connect-consent → data-sources (#3513) → done
                    (orientation removed per epic #2534).
                    All other steps (install/seed/decide) are agent-side or
                    archived. Copy from wizardFlow.js (DE2E-2: 'Organization',
                    never 'team'/'workspace' in user-facing labels). */}
                <div className="wizard" ref={wizardCardRef} tabIndex={-1}>
                  <span className="sr-only" role="status" aria-live="polite">{wizardStepAnnounce}</span>
                  <div className="wizard-progress">
                    {WIZARD_STEPS.map((s, i) => (
                      <span key={s.id} className={'wizard-step' + (i === wizardStep ? ' active' : (i < wizardStep ? ' done' : ''))} />
                    ))}
                  </div>
                  {/* #2487/#2364 resolved into #2912's header: the visible title
                      and sub moved into `.welcome-head` above (stage <h1> through
                      the shared `wizardStageLabel`, which branches step 0 on
                      `welcomeHasOrg` to 'Your Organization' AND drives the sr-only
                      announce — the never-diverge invariant #2364 round-1 wanted),
                      so no in-card `.wizard-title`/`.wizard-sub` may come back
                      here: that duplication is exactly what #2912's defect 5
                      removed. The setup-guide resume copy from #2487 is
                      untouched. */}

                  {wizardStep === 0 && (
                    <div className="org-create">
                      {welcomeHasOrg ? (
                        // #2323 (Option B): the account already has an org —
                        // this step is a READ-ONLY summary, never a second
                        // mint (re-entry / invite-held paths). The wizard
                        // advances to the fork card.
                        <>
                          <p className="dim" style={{ marginBottom: '0.9rem' }}>
                            You're set up in <strong>{shownOrgName || 'your organization'}</strong>. Next, choose how you'll use Tortoise.
                          </p>
                          <div className="wizard-nav-actions">
                              <button type="button" className="btn-primary" onClick={() => setWizardStep(1)}>Continue →</button>
                            </div>
                        </>
                      ) : (
                        // #2323 (Option B): the first-run provisioning door —
                        // the typed name creates the ONE org (tenant-provision,
                        // deterministic org_id). #2324: value is state-only —
                        // no prefill fallback chain that resurrects text on
                        // delete, and no phantom org name to fight.
                        <form aria-busy={wizardOrgBusy} onSubmit={(event) => { event.preventDefault(); handleWizardCreateOrg() }}>
                          <label className="small" style={{ display: 'flex', flexDirection: 'column', gap: '0.3rem', marginBottom: '0.6rem' }}>
                            <span className="dim small">Organization name</span>
                            <input
                              value={wizardOrgName}
                              onChange={(e) => setWizardOrgName(e.target.value)}
                              placeholder="e.g. acme"
                              aria-label="Organization name"
                              autoFocus
                              maxLength={64}
                              style={{ padding: '0.5rem 0.7rem', background: 'var(--surface,#0d1a2d)', border: '1px solid var(--border,#1e293b)', borderRadius: 8, fontSize: 14 }}
                            />
                          </label>
                          <div className="website-seed-fields org-website">
                            <label htmlFor="org-website">Website (optional)</label>
                            <input
                              id="org-website"
                              type="text"
                              inputMode="url"
                              autoComplete="url"
                              className="website-seed-input"
                              placeholder="example.com"
                              value={wizardWebsite}
                              aria-invalid={Boolean(websiteError)}
                              aria-describedby="org-website-help"
                              onChange={(e) => { setWizardWebsite(e.target.value); setWebsiteError('') }}
                            />
                            <span className="dim small" id="org-website-help">
                              We’ll read your public pages to start your business map while you finish setup.
                            </span>
                            {websiteError && <span className="error" role="alert">{websiteError}</span>}
                          </div>
                          {wizardOrgError && (
                            <p className="error" role="alert" style={{ marginBottom: '0.9rem' }}>{wizardOrgError}</p>
                          )}
                          {(!pendingInvites || pendingInvites.length === 0) && (
                            <p className="dim small" style={{ margin: '0 0 0.9rem', lineHeight: 1.5, fontStyle: 'italic' }}>
                              Looking to join an existing organization? Ask your admin to invite you to your email, then reload this page.
                            </p>
                          )}
                          <div className="wizard-nav-actions">
                              <button type="submit" className="btn-primary" disabled={wizardOrgBusy} aria-busy={wizardOrgBusy}>
                                {wizardOrgBusy && <InlineSpinner />}
                                {wizardOrgBusy ? 'Creating…' : 'Create Organization'}
                              </button>
                            </div>
                        </form>
                      )}
                      {pendingInvites && pendingInvites.length > 0 && (
                        <div className="pending-invites" style={{ marginTop: '1.25rem', paddingTop: '1rem', borderTop: '1px solid var(--border,#1e293b)' }}>
                          <p className="dim small" style={{ margin: '0 0 0.5rem' }}>Or accept an invitation to join an existing organization:</p>
                          {pendingInvites[0] && pendingInvites[0]._loadError ? (
                            // #2361 review-r2 (P3): a failed load must NOT render
                            // as an actionable 'Invitation' row — mirror the
                            // account-menu error branch.
                            <p className="dim small" role="alert">{pendingInvites[0]._loadError}</p>
                          ) : pendingInvites.map((inv) => (
                            <div key={inv.invitation_id} style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '0.4rem' }}>
                              <span className="small">{inv.org_name || 'Invitation'}</span>
                              {inv.error && <span className="account-invite-error small" role="alert">{inv.error}</span>}
                              <div style={{ display: 'flex', gap: '0.4rem' }}>
                                <button type="button" className="ghost small" onClick={() => acceptPendingInvite(inv)} disabled={pendingInvitesBusy !== ''} aria-busy={pendingInvitesBusy === inv.invitation_id}>
                                  {pendingInvitesBusy === inv.invitation_id && <InlineSpinner />}
                                  {pendingInvitesBusy === inv.invitation_id ? 'Joining…' : 'Accept'}
                                </button>
                                <button type="button" className="ghost small" onClick={() => declinePendingInvite(inv)} disabled={pendingInvitesBusy !== ''}>Decline</button>
                              </div>
                            </div>
                          ))}
                        </div>
                      )}
                    </div>
                  )}

                  {wizardStep === 1 && (
                    <div className="fork-card">
                      {wizardForkError && (
                        <p className="error" role="alert" style={{ marginBottom: '0.9rem' }}>{wizardForkError}</p>
                      )}
                      {/* ⛔ A REAL ANSWER, NOT ANY TRUTHY VALUE (#14907 stage 6
                          final review, P2): a graph-down projection serves every
                          FLOW key as the string 'unavailable'
                          (`state.py::flow_unavailable`), which is truthy and not
                          'build' — so `wizardFork ?` rendered "You chose internal
                          setup." over an Organization the server could not read. */}
                      {forkAnswered ? (
                        <p className="dim" style={{ marginBottom: '0.9rem' }}>
                          {/* ⛔ "You chose" is only true of a value the USER
                              picked (#14907 stage 6 review, P2). A COMPACT
                              Organization INHERITED its fork at creation and is
                              never asked the card (#2005 ind.4), so the
                              inherited value must be stated, not attributed to
                              a choice this path never made. */}
                          {(onboarding && onboarding.compact === true) ? (
                            <>This Organization is set to <strong>{wizardFork === 'build' ? 'build an application on top' : 'internal setup'}</strong>.</>
                          ) : (
                            <>You chose <strong>{wizardFork === 'build' ? 'build an application on top' : 'internal setup'}</strong>.</>
                          )}
                          {/* #14907 stage 6: the changeability clause renders ONLY
                              while the server would accept a change
                              (`forkAnswerChangeable` mirrors `write_fork`'s
                              `CHANGEABLE_WHILE_OPEN` gate). A complete
                              Organization keeps the read-only sentence — the card
                              must never claim an affordance the server refuses.
                              The sentence names the answer the CARD is showing
                              (`wizardFork`: the local pick first, then the
                              projection), so a change does not leave the stale
                              server value named in the same breath. */}
                          {forkChangeable ? ' You can change this until setup is finished.' : ''}
                        </p>
                      ) : null}
                      {onboarding && !onboarding.fork && onboarding.fork_unsure_at && (
                        <p className="dim" style={{ marginBottom: '0.9rem' }}>
                          You told us you're <strong>not sure yet</strong> — pick an option now, or continue without choosing.
                        </p>
                      )}
                      <div className="fork-options" style={{ display: 'flex', flexDirection: 'column', gap: '0.6rem', marginBottom: '1rem' }}>
                        {WIZARD_FORK_OPTIONS.map((opt) => {
                          // #14907 stage 6 — THE WHOLE RULE, in one place (an
                          // earlier block also described the deferral lock this
                          // round deleted; it is gone rather than left to
                          // contradict what follows). An option is disabled for
                          // exactly two reasons:
                          //   1. the write is in flight (`wizardForkBusy`);
                          //   2. the Organization cannot change its answer —
                          //      complete or compact (`forkAnswerChangeable`) —
                          //      AND there is something here to change: an answer
                          //      already exists, or the option is the deferral
                          //      (which `write_fork_unsure_at` refuses on such an
                          //      org). A FIRST answer stays possible, because
                          //      `write_fork`'s `'set'` arm ignores status and
                          //      compact — a grandfathered COMPLETE org with
                          //      `fork` NULL really can answer for the first time.
                          // WHILE SETUP IS OPEN every option is enabled, including
                          // the deferral after an answer: the spec says
                          // "'Not sure yet — decide later' stays clickable (it is
                          // designed to be re-answerable; today it locks)", and
                          // such a deferral CLEARS the answer server-side.
                          //
                          // ⚠️ THE CURRENT ANSWER IS DELIBERATELY NOT DISABLED
                          // (#14907 stage 4 review, P2 — the first cut's comment
                          // claimed it was): clicking it re-POSTs the same value,
                          // which the server answers `same`/200 (idempotent), and
                          // on the self arm it re-advances to the connect step — a
                          // harmless, occasionally useful no-op. Disabling it
                          // would also make the `aria-pressed` answer unclickable
                          // for no gain.
                          //
                          // ⛔ AND `forkAnswerChangeable` GATES A CHANGE, NOT A
                          // FIRST ANSWER (#14907 stage 6 final review, P2):
                          // `write_fork`'s `'set'` arm ignores status and compact,
                          // so a grandfathered COMPLETE Organization with `fork`
                          // still NULL really can answer for the first time —
                          // disabling all three there contradicted the footer's
                          // own sentence two lines below.
                          //
                          // ⛔ AND THE DEFERRAL IS NEVER DISABLED WHILE SETUP IS
                          // OPEN (final review, P2): the spec says "'Not sure yet
                          // — decide later' stays clickable (it is designed to be
                          // re-answerable; today it locks)", and a deferral after
                          // an answer now CLEARS it server-side
                          // (`write_fork_unsure_at`). The old
                          // `opt.id === 'unsure' && !!wizardFork` arm rebuilt the
                          // exact lock the spec deletes, and contradicted the
                          // option's own sentence ("nothing is locked in").
                          const isCurrent = wizardFork === opt.id
                          const lockedByCompletion = !forkChangeable
                          const disabled = wizardForkBusy
                            || (lockedByCompletion
                                && (forkAnswered || opt.id === 'unsure'))
                          return (
                          <button
                            key={opt.id}
                            type="button"
                            className={isCurrent ? 'fork-option active' : 'fork-option'}
                            aria-pressed={isCurrent}
                            aria-busy={wizardForkBusy && wizardForkPending === opt.id}
                            disabled={disabled}
                            onClick={() => handleWizardFork(opt.id)}
                            style={{ display: 'flex', flexDirection: 'column', gap: '0.25rem', textAlign: 'left', padding: '0.7rem 0.9rem', border: '1px solid var(--border,#1e293b)', borderRadius: 8, background: 'var(--surface,#0d1a2d)', cursor: disabled ? 'default' : 'pointer' }}
                          >
                            <strong>{wizardForkBusy && wizardForkPending === opt.id && <InlineSpinner />}{opt.label}</strong>
                            <span className="dim small">{opt.description}</span>
                          </button>
                          )
                        })}
                      </div>
                      {(wizardForkChosen === 'build' || (onboarding && onboarding.fork === 'build')) && (
                        <div className="catalog-placeholder" style={{ marginBottom: '1rem', padding: '0.7rem 0.9rem', border: '1px solid var(--border,#1e293b)', borderRadius: 8 }}>
                          <p className="dim small" style={{ margin: '0 0 0.5rem' }}><strong>Build catalog</strong> — the indexers and extractors you can build with:</p>
                          {resolveBuildCatalog(wizardCatalog).map((mod) => (
                            <div key={mod.name} style={{ marginBottom: '0.35rem' }}>
                              <strong className="small">{mod.name}</strong>{' '}
                              <span className="dim small">({mod.kind}) — {mod.description}</span>
                            </div>
                          ))}
                        </div>
                      )}
                      <div className="wizard-nav">
                        <button type="button" className="ghost" onClick={() => setWizardStep(0)}>← Back</button>
                        <div className="wizard-nav-actions">
                          {forkAnswered ? (
                            <button type="button" className="btn-primary" onClick={() => setWizardStep(2)}>Continue →</button>
                          ) : (
                            // The changeability clause renders only where the
                            // server would accept a change — otherwise this
                            // footer contradicted the disabled options above it
                            // (a complete or compact Organization).
                            <p className="dim small" style={{ margin: 0 }}>
                              {forkChangeable
                                ? "Pick how you'll use Tortoise — you can change it until setup is finished."
                                : "Pick how you'll use Tortoise."}
                            </p>
                          )}
                        </div>
                      </div>
                    </div>
                  )}

{wizardStep === 2 && (isBuildFork ? (
                    <div className="connect-build">
                      {/* #2912 (PR-gate UX): the build fork used to keep the old
                          ad-hoc layout (0.4rem captions, inline margins) while
                          its sibling owner path got h1 → numbered h2 blocks, so
                          the same step looked like two different products. Same
                          block structure here: 1 = key, 2 = the SDK call. */}
                      <WizardBlock step={1} title={harnessKey ? 'Your API key' : 'Get your API key'}>
                        {harnessKey ? (
                          <>
                            <p className="dim small" style={{ marginBottom: '0.4rem' }}>
                              Copy your API key now.
                            </p>
                            <div style={{ display: 'flex', gap: '0.5rem', alignItems: 'center' }}>
                              <code style={{ flex: 1, padding: '0.6rem 0.8rem', background: 'var(--surface,#0d1a2d)', border: '1px solid var(--border,#1e293b)', borderRadius: 8, fontSize: 13, wordBreak: 'break-all' }}>
                                {harnessKey}
                              </code>
                              <button type="button" className="btn-primary" onClick={(e) => copyInline(e, harnessKey, 'Copy')}>
                                Copy
                              </button>
                            </div>
                            <p className="wizard-note">{KEY_VISIBILITY_NOTE}</p>
                          </>
                        ) : (
                          <>
                            {wizardKeyAffordance}
                            <div style={{ marginTop: '0.6rem' }}>
                              {/* #3218: this arm is the NO-KEY branch (no
                                  plaintext is on screen here), so the clears
                                  below are belt-and-braces. The exits that
                                  actually hold a key are wizardComplete and the
                                  header escape — both of which also drop
                                  welcomeKey. This handler is kept in step with
                                  them so the `wizardDurable*` state can never
                                  outlive the step on any path. review cycle 6 (item 6): that contract includes
                                  `wizardDurableCapped` — this was the one exit cycle 5
                                  missed, so a capped build-fork owner who left via
                                  this link and re-entered without a fresh mint
                                  attempt kept the done screen's "(running it
                                  creates a fresh key)" clause suppressed. */}
                              <button type="button" className="ghost small" onClick={() => { window.history.replaceState({}, '', '#/keys'); setWelcomeMode(false); setWizardDurableKey(''); setWizardDurablePaste(''); setWizardDurableError(''); setWizardShowPaste(false); setWizardDurableCapped(false); setTab('keys'); finishWelcomeLoads('keys') }}>
                                Manage API keys →
                              </button>
                            </div>
                          </>
                        )}
                      </WizardBlock>

                      {harnessKey && (
                        <WizardBlock step={2} title="Call the SDK">
                          <p className="dim" style={{ margin: 0, lineHeight: 1.6 }}>
                            Run this to verify your API key and file your first memory — it creates your graph.
                          </p>
                          <pre className="snippet" style={{ margin: 0 }}>
{`curl https://api.premiselabs.co/v1/points \\
  -H "Authorization: Bearer ` + harnessKey + `" \\
  -H "Content-Type: application/json" \\
  -d '{\"content\":\"my first application is set up\"}'`}
                          </pre>
                          <div style={{ display: 'flex', gap: '0.75rem', alignItems: 'center' }}>
                            <button type="button" className="btn-primary" onClick={wizardHarnessContinue} disabled={wizardConnectBusy} aria-busy={wizardConnectBusy}>
                              {wizardConnectBusy && <InlineSpinner />}
                              {wizardConnectBusy ? 'Checking…' : "I've set it up — Continue →"}
                            </button>
                            <a className="ghost" href={SDK_DOCS_HREF} target="_blank" rel="noreferrer">
                              SDK documentation →
                            </a>
                          </div>
                        </WizardBlock>
                      )}

                      <div className="wizard-nav">
                        <button type="button" className="ghost" onClick={() => setWizardStep(1)}>← Back</button>
                        <div className="wizard-nav-actions">
                          <button type="button" className="ghost" onClick={() => { setWizardPaused(true); setWizardStep(3) }}>Skip for now</button>
                        </div>
                      </div>
                    </div>
                  ) : (!capNotice ? (
                    (() => {
                      // #2912: two-level chooser — the FAMILY (Claude/Codex/
                      // Cursor/Pi) then the SURFACE (Claude Code/Desktop/Web;
                      // Codex CLI/Desktop). `wizardHarness` stays the leaf id
                      // every payload lookup already keys on.
                      // #14907: NOTHING is active on load. `activeFamily` is the
                      // family whose surfaces are REVEALED (a family click opens
                      // them without selecting one), falling back to the family
                      // of an already-made pick so the resume path (the done
                      // step links back here) shows the existing selection
                      // without a stored copy. The old
                      // `|| HARNESS_FAMILIES[0]` fallback is what visually
                      // selected Claude before the user had clicked anything.
                      const familyById = (id) => HARNESS_FAMILIES.find((f) => f.id === id) || null
                      const activeFamily = familyById(wizardFamilyOpen) || harnessFamilyOf(wizardHarness)
                      const surfaces = activeFamily ? activeFamily.surfaces : []
                      // The advance label follows the PRIMARY pick (the first
                      // ticked), which is also the harness the later steps read —
                      // …and a MIXED selection (a key-less leaf plus a keyed one)
                      // must not read as key-less: the group below asks for a key.
                      return (
                        <div className="harness-connect">
                          <div className="harness-chooser">
                            <p className="wizard-field-label">Your harness</p>
                            <div className="harness-families" role="group" aria-label="Harness">
                              {HARNESS_FAMILIES.map((f) => {
                                // #14907 wave 3: the picker is a CHECKLIST. A family's
                                // leaves are its surfaces, or itself when it has none.
                                const leaves = f.surfaces.length > 0 ? f.surfaces.map((x) => x.id) : [f.id]
                                const picked = leaves.filter((id) => wizardHarnesses.includes(id))
                                const seen = leaves.some((id) => harnessConnectionEvidence(onboarding, id))
                                return (
                                  <React.Fragment key={f.id}>
                                  {/* ⛔ code-review P1/P2: the evidence tick is DECORATIVE
                                      (aria-hidden), so the fact it carries — the server holds
                                      per-harness evidence for this family — needs a text
                                      alternative, or it reaches assistive tech nowhere (the
                                      strip states it only for TICKED leaves, and
                                      `aria-pressed` here says which family is OPEN, not which
                                      is connected). ⛔ It must NOT live inside the button: any
                                      text there joins the accessible NAME, which renamed the
                                      control "Claude — connected" and broke four Playwright
                                      journeys that locate it by `name="Claude", exact=True`
                                      (measured: `4 failed, 49 passed` against a real preview).
                                      A described-by sibling states the same fact without
                                      touching the name. */}
                                  {seen && (
                                    <span className="sr-only" id={`harness-seen-family-${f.id}`}>connected</span>
                                  )}
                                  <button type="button"
                                    className={'harness-family' + (activeFamily && activeFamily.id === f.id ? ' active' : '')}
                                    aria-pressed={picked.length > 0}
                                    aria-expanded={Boolean(activeFamily && activeFamily.id === f.id)}
                                    aria-describedby={seen ? `harness-seen-family-${f.id}` : undefined}
                                    /* ⛔ #14907 wave 3: this row carries TWO facts and each has its
                                       own ARIA state — collapsing them is how the last two rounds
                                       broke something.
                                         * `aria-pressed` = HAS A TICKED LEAF. For a
                                           single-surface family (Cursor / Pi / ChatGPT) this row is
                                           the toggle itself, so pressed is the only signal
                                           assistive tech has that the leaf is picked. Pointing it at
                                           "revealed" made a second click read as no change.
                                         * `aria-expanded` = THIS FAMILY'S SURFACES ARE SHOWING
                                           (the visual `.active`). That is a disclosure state, which
                                           is what `aria-expanded` is for; it used to ride
                                           `aria-pressed`, where it displaced the toggle state.
                                       `data-picked` stays as the same fact for the journeys that
                                       clear the checklist: a test may not depend on which of the
                                       two a11y attributes carries it. */
                                    data-picked={picked.length > 0 ? 'true' : undefined}
                                    onClick={() => {
                                      setWizardCopied(''); setCopiedStep(''); setWizardDurableError('')
                                      // #14907 / #15970: a multi-surface family click REVEALS
                                      // its surfaces without selecting one; a single-surface
                                      // family toggles itself and, when unticked, never steals
                                      // `wizardFamilyOpen` (keeping any remaining multi-surface
                                      // family's sub-pills visible and clearing stale `.active`).
                                      setWizardFamilyOpen((prev) => nextWizardFamilyOpen(prev, f, picked.length > 0))
                                      if (f.surfaces.length === 0) toggleWizardHarness(f.id)
                                    }}>
                                    {f.name}
                                    {/* #14907 wave 3 (DECISION 12): THE CHECKMARK. It shows
                                        only where the server holds per-harness evidence for
                                        one of this family's leaves — never inferred from
                                        another harness, never from a self-reported client
                                        name (the MCP spec says `clientInfo` is not verified
                                        and `client_identity.py` already refuses to trust it),
                                        and never for the three teach-human leaves, whose OAuth
                                        attribution is the NEXT wave. */}
                                    {seen && <span className="harness-check" aria-hidden="true"> ✓</span>}
                                  </button>
                                  </React.Fragment>
                                )
                              })}
                            </div>
                            {activeFamily && surfaces.length > 0 && (
                              <div className="harness-surfaces" role="group" aria-label={`${activeFamily.name} surface`}>
                                {surfaces.map((sf) => {
                                  const on = wizardHarnesses.includes(sf.id)
                                  const seen = harnessConnectionEvidence(onboarding, sf.id)
                                  return (
                                    <React.Fragment key={sf.id}>
                                    {/* same text alternative as the family row: a described-by
                                        sibling, never text inside the button (the name is how
                                        every journey and every screen reader finds it) */}
                                    {seen && (
                                      <span className="sr-only" id={`harness-seen-surface-${sf.id}`}>connected</span>
                                    )}
                                    <button type="button"
                                      className={'harness-surface' + (on ? ' active' : '')}
                                      aria-pressed={on}
                                      aria-describedby={seen ? `harness-seen-surface-${sf.id}` : undefined}
                                      onClick={() => { setWizardFamilyOpen(activeFamily.id); toggleWizardHarness(sf.id) }}>
                                      <span className="harness-surface-name">
                                        {sf.name}
                                        {seen && <span className="harness-check" aria-hidden="true"> ✓</span>}
                                      </span>
                                      {sf.hint && <span className="harness-surface-hint">{sf.hint}</span>}
                                    </button>
                                    </React.Fragment>
                                  )
                                })}
                              </div>
                            )}
                          </div>
                          {/* #14907 wave 3: ONE GROUP PER TICKED HARNESS, in
                              tick order. Each carries its own blocks, its own status
                              line and its own Re-check; a group is named above its
                              blocks only when more than one is ticked (one harness is
                              the common case and needs no heading). */}
                          {wizardHarnesses.map((leaf) => (
                            <div className="harness-connect-group" key={leaf}>
                              {wizardHarnesses.length > 1 && (
                                <p className="harness-group-title">{harnessDisplayName(leaf)}</p>
                              )}
                              {renderHarnessGroup(leaf)}
                            </div>
                          ))}


                          <div className="wizard-nav">
                            <button type="button" className="ghost" onClick={() => setWizardStep(1)}>← Back</button>
                            <div className="wizard-nav-actions">
                              <button type="button" className="btn-primary" onClick={wizardHarnessContinue} disabled={wizardConnectBusy || !wizardHarness} aria-busy={wizardConnectBusy}>
                                {wizardConnectBusy && <InlineSpinner />}
                                {wizardConnectBusy ? 'Checking…' : (allKeyless
                                  ? (HARNESS_CONTINUE_LABEL[wizardHarness] || "I've connected it — Continue →")
                                  /* #3232 HISTORY: the group USED to be keyed on the
                                     same derivation as the procedure split (`agentDriven2Step`),
                                     so a second literal leaf list here left the newly two-block
                                     Claude Code / Codex reading the single-prompt label.
                                     #14907 made every non-keyless leaf read ONE destination
                                     literal (`agentDriven2Step` is now read for the procedure
                                     split only), so the coupling this comment described no longer
                                     exists — the property that must survive is the destination
                                     literal, not a shared group key. */
                                  : 'Done — continue to data sources')}
                              </button>
                              {/* ⛔ #14907 — "Skip for now" is REMOVED from THIS
                                  arm (the picker/procedure arm). The advance
                                  button is the only forward control here; Back
                                  still leaves the step. A skip used to set
                                  `wizardPaused` and jump to the pages after this
                                  one, which is the state whose heading the spec
                                  deletes.
                                  ⛔ DELIBERATE DEPARTURE (recorded in PR #14918's
                                  OVERRIDES): the OTHER two connect-step navs —
                                  the build fork below and the mint-cap remedy
                                  after it — KEEP their skip, because with no key
                                  in hand it is the only forward control in
                                  their nav row: the build fork's advance lives
                                  INSIDE its `{harnessKey && (…)}` block, and
                                  the cap arm renders `Continue to data sources`
                                  only once `wizardDurableKey` exists. Deleting
                                  the skip would leave a keyless build-fork user
                                  and a capped owner/admin who cannot mint a key
                                  with nothing but "← Back". */}
                            </div>
                          </div>
                        </div>
                      )
                    })()
                  ) : (
                    <div className="harness">
                      {/* #2865: the ONLY remaining body here is the mint-cap
                          remedy (capNotice is set only by the Keys-tab
                          create/rotate 402s, both owner/admin-only — the
                          wizard mint's 402 sets wizardDurableError, not
                          this), so the pre-#2865 member arm —
                          "Only owners and admins can create API keys…" above a
                          paste row — is gone: members now reach the chooser
                          above and get the paste escape on a keyed leaf. */}
                      <p className="dim" style={{ margin: '0.9rem 0 0', lineHeight: 1.6 }}>
                        {capNotice}
                      </p>
                      <button type="button" className="ghost" onClick={() => setWizardHarnesses([])}>
                        Choose another agent
                      </button>
                      {wizardPasteRow}
                      <div className="wizard-nav" style={{ marginTop: '0.75rem' }}>
                        <button type="button" className="ghost" onClick={() => setWizardStep(1)}>← Back</button>
                        <div className="wizard-nav-actions">
                          {wizardDurableKey && (
                            <button type="button" className="btn-primary" onClick={wizardHarnessContinue} disabled={wizardConnectBusy} aria-busy={wizardConnectBusy}>
                              {wizardConnectBusy && <InlineSpinner />}
                              {/* cycle 9: same correction as the arm above — the
                                  destination is the data-sources step
                                  (`wizardHarnessContinue` ends in `setWizardStep(3)`),
                                  so "Continue to dashboard" named a place the button
                                  never goes. */}
                              {wizardConnectBusy ? 'Checking…' : 'Continue to data sources'}
                            </button>
                          )}
                          <button type="button" className="ghost" onClick={() => { setWizardPaused(true); setWizardStep(3) }}>Skip for now</button>
                        </div>
                      </div>
                    </div>
                  )))}

                  {/* #14907 WAVE 3 (DECISION 13) — THE ADVANCE WARNING.
                      Raised by `wizardHarnessContinue` when nothing has been
                      observed for a harness this product CAN observe, so it never
                      blocks: "Continue anyway" is always on offer, and the second
                      route is the point — a prompt to hand the agent, because the
                      agent is the only party that can see the tools, the config
                      and the error. The heading is the same sentence the status
                      strip prints, from the same helper, so the two cannot say
                      different things about one fact.
                      ⛔ It renders at the STEP level, outside the picker branch:
                      the cap-remedy arm advances through the same handler and
                      would otherwise get a dialog it could not dismiss. */}
                  {wizardStep === 2 && wizardAdvanceWarn && (
                    <div className="modal-backdrop" onClick={() => setWizardAdvanceWarn(null)}>
                      <div
                        className="modal wizard-advance-warn"
                        role="dialog"
                        aria-modal="true"
                        aria-labelledby="wizard-advance-warn-title"
                        ref={wizardAdvanceWarnRef}
                        tabIndex={-1}
                        onClick={(e) => e.stopPropagation()}
                        onKeyDown={(e) => {
                          // #2392: APG modal containment — Tab wraps inside the
                          // dialog, Escape is the same "stay here" outcome as
                          // "Let me try again" (it does not advance).
                          if (e.key === 'Tab') {
                            if (containTabFocus(e.currentTarget, { shiftKey: e.shiftKey })) e.preventDefault()
                          } else if (e.key === 'Escape') {
                            setWizardAdvanceWarn(null)
                          }
                        }}
                      >
                        <h3 id="wizard-advance-warn-title">
                          {harnessNotSeenLine(harnessNameList(wizardAdvanceWarn.names))}
                        </h3>
                        <div style={{ display: 'flex', gap: '0.75rem', alignItems: 'center', margin: '0.9rem 0 0' }}>
                          {/* The two controls, in the owner's order: staying is
                              the ghost, advancing is the primary — a warning the
                              user asked to leave must not make leaving the
                              quieter choice. */}
                          <button type="button" className="ghost" onClick={wizardAdvanceWarningRetry}>Let me try again</button>
                          <button type="button" className="btn-primary" onClick={wizardAdvanceWarningContinue}>Continue anyway</button>
                        </div>
                        <p className="dim" style={{ margin: '1.1rem 0 0.4rem' }}>
                          If it keeps failing, give your agent this to find out why:
                        </p>
                        {/* Harness-AGNOSTIC on purpose (DECISION 13), so it carries
                            no copy-attribution beacon — there is no per-harness
                            pair to attribute it to. */}
                        <WizardPromptCard text={HARNESS_DIAGNOSTIC_PROMPT} label={COPY_PROMPT_LABEL} />
                      </div>
                    </div>
                  )}

                  {/* #3513 (epic #1714 R1): the Data-sources step. The grid is
                      the SAME MemorySources component Settings mounts — one
                      presentation of the source list in the product, no
                      competing toggle list. Continue does NOT block on an
                      incomplete connection (blocking an opt-in wizard is worse
                      than a partial state); Continue advances to `done`
                      (index 4), and the done step names what did not
                      finish. */}
                  {wizardStep === 3 && (
                    <div className="data-sources">
                      <p className="dim" style={{ lineHeight: 1.6 }}>
                        Choose what Tortoise should remember. Everything here is optional, and you can
                        change it anytime in Settings → Integrations.
                      </p>
                      <MemorySources
                        {...memorySourcesProps}
                        order={DATA_SOURCES_ORDER}
                        surface={DEMAND_SURFACE_WIZARD}
                        wizardHarness={harnessPickEstablished ? wizardHarness : null}
                      />
                      {isOwnerAdmin && (
                        <HostedConnectorsPanel
                          key={`wiz-${currentOrgId || team?.org_id || team?.id || 'org'}`}
                          api={api}
                          orgId={currentOrgId || team?.org_id || team?.id}
                          graphs={graphs}
                          surface="wizard"
                          initialOpenSource={hostedConnectorReturn?.sourceType || null}
                          initialReturnStatus={hostedConnectorReturn?.status || null}
                          initialReturnReason={hostedConnectorReturn?.reason || null}
                          initialOAuthPayload={hostedConnectorReturn?.status === 'oauth_callback' ? { code: hostedConnectorReturn.code, state: hostedConnectorReturn.state } : null}
                          onClearReturn={clearHostedConnectorReturn}
                        />
                      )}
                      <div className="wizard-nav">
                        <button type="button" className="ghost" onClick={() => setWizardStep(2)}>← Back</button>
                        <div className="wizard-nav-actions">
                          {/* ⛔ #14918 review cycle 6: this arm used to render
                              TWO forward controls side by side. `Skip` wrote
                              `wizardPaused` and advanced to the SAME step as
                              `Continue`, and `wizardStageLabel` no longer
                              selects on `paused` (wizardFlow.js), so the two
                              were identical in outcome — a redundant control
                              and a write to state nothing reads. One forward
                              control; Back is the only way out. */}
                          <button
                            type="button"
                            className="btn-primary"
                            onClick={() => {
                              // #16013 (Option 2): persist that the user reviewed Step 4 so
                              // resumeStep() advances past Additional data sources to Done.
                              api(`/v1/onboarding/state${onboardingTeamQ()}`, {
                                method: 'PATCH',
                                useSession: true,
                                body: JSON.stringify({ data_sources_reviewed: true }),
                              }).then(() => refreshOnboarding()).catch(() => {})
                              setWizardStep(4)
                            }}
                          >Continue →</button>
                        </div>
                      </div>
                    </div>
                  )}

                  {wizardStep === 4 && (
                    <div className="done">
                      {isBuildFork ? (
                        // #3428/#2937 (lane B3, review cycle 2 P1-2): the build
                        // fork never offers a harness — its step 2 is the SDK
                        // call (`POST /v1/points`). The self-fork body would be
                        // false twice here: "hasn't filed anything" is false the
                        // moment the user runs the wizard's own curl, and a
                        // harness name would be one the branch never offered
                        // (since #14907 nothing is pre-selected).
                        //
                        // ⛔ #14907 WAVE 3 — WHY THIS ARM SURVIVES THE SUCCESS
                        // SCREEN: DECISION 12 moves connection checking into the
                        // HARNESS step, and this fork has no harness step. Its
                        // step 2 IS the SDK call, so this page is the only place
                        // the build-fork user is ever told what the server
                        // observed about their app. Deleting it would not slim a
                        // page, it would remove that fork's only feedback. What
                        // DECISION 12 does delete applies here too, and is gone:
                        // the unconditional "GitHub was not connected" sentence
                        // (a data source reported on a page that is not about it)
                        // and both exit buttons (the header carries one).
                        //
                        // #5378: the rationale that used to sit here ("no REST
                        // route reaches `_maybe_onboarding_auto_complete()` —
                        // only the MCP tools do", verified 2026-09-16) went
                        // STALE on 2026-09-22. #3670 made `POST /v1/points` file
                        // `harness-connected` when the credential is an agent's
                        // and the key is not graph-bound
                        // (`hosted_api.py::_maybe_file_harness_connected`), and
                        // the build fork's step 2 IS that call — so this body
                        // must not claim the REST route cannot mark the
                        // connection.
                        serverHarnessConnected ? (
                          <>
                            <p aria-hidden="true" style={{ fontSize: 26, lineHeight: 1.2, margin: '0 0 0.15rem' }}>✓</p>
                            <p style={{ fontWeight: 600, margin: '0 0 0.5rem' }}>Connected</p>
                            <p className="dim" style={{ lineHeight: 1.6 }}>
                              You can query your project's graph, use it to make decisions, and embed it in your workflows.
                            </p>
                            <p className="dim" style={{ fontWeight: 600, margin: '0.9rem 0 0' }}>
                              Keep calling the SDK from your app.
                            </p>
                          </>
                        ) : (
                          // review cycle 6 (item 1), rewritten in wave 3: the stall
                          // notice below is now THIS arm's own (`!serverHarnessConnected
                          // && isBuildFork`) — it keys on the poll AND the fork, because
                          // the self arm makes no live-update promise left to soften.
                          // So the two sentences must agree: a screen that carries the
                          // notice cannot claim the connection simply shows up on its
                          // own when the poll has stalled.
                          <p className="dim" style={{ lineHeight: 1.6 }}>
                            Your project's graph is set up, but we can't tell it's connected yet — Tortoise
                            marks a project connected when a write arrives through its agent tools or
                            the <code>/v1/points</code> REST call. Connect an agent to Tortoise
                            and {wizardConnectPollStalled
                              ? "we'll show it as soon as we can check"
                              : 'it shows up here on its own'}.
                          </p>
                        )
                      ) : (
                        // ── #14907 WAVE 3 (DECISION 12): THE SUCCESS SCREEN ──────
                        // Four things and nothing else: the heading ("You're all
                        // set", from WIZARD_STEPS[4]), the one line
                        // (`wizardStepSub`, the header lede), the owner's prompt
                        // VERBATIM in a copyable block, and ONE control.
                        //
                        // ⛔ DELETED from this page, all of it owner-rejected, and
                        // not to be re-introduced "for balance":
                        //   * "We haven't seen <harness> call Tortoise yet — …"
                        //     (owner: "wtf does that mean") — and with it the
                        //     derived harness name, the derived remedy clause and
                        //     the capture claim. Every one of them reported the
                        //     CONNECTION, which is now the harness step's job
                        //     (its status strip, its Re-check and the warning
                        //     popup on advance).
                        //   * "GitHub was not connected, so issue and document
                        //     indexing will start once the connection completes.
                        //     Back to sources" — printed unconditionally whenever
                        //     the Organization's GitHub flag was off, whether or
                        //     not the user ever touched GitHub. A data source must
                        //     never be reported on a page that is not about it.
                        //   * "Open Setup guide" and "Go to dashboard" — the
                        //     header already carries a dashboard exit.
                        //   * the two Back affordances and the poll's stall notice:
                        //     this page no longer makes a live-update promise, so
                        //     there is nothing to soften, and a success screen with
                        //     a way backwards is a page that has not finished.
                        // The header's <h1> and lede are this page's title and one
                        // line (wizardStageLabel / wizardStepSub) — rendering them
                        // again here would say one thing twice in one viewport.
                        // ── #15763 (owner ruling 2026-12-10, OVERRIDES #14907 DECISION 12):
                        // Step 5 keeps the clean success screen and adds a lightweight
                        // starter prompt switcher (Product / Engineering / Founder)
                        // plus a 1-line persistent-memory payoff note (no em dashes).
                        // ⛔ #16018 (owner-authored, 2026-12-12) adds a 4th Day-1 seeding
                        // chip, so the switcher is no longer 3 chips.
                        // OVERRIDES: #15763 DECISION 3's 3-chip count. The owner asked for a
                        // starter onboarding/seeding prompt covering distilled repo docs.
                        (() => {
                          const activeDecide = DECIDE_PROMPT_OPTIONS.find((opt) => opt.id === wizardDecideOption) || DECIDE_PROMPT_OPTIONS[0]
                          return (
                            <FirstActions
                              orgId={currentOrgId || orgIdRef.current}
                              websiteStatus={websiteStatus}
                              options={DECIDE_PROMPT_OPTIONS}
                              selected={activeDecide.id}
                              onSelect={setWizardDecideOption}
                            >
                              <WizardPromptCard
                                text={activeDecide.text}
                                label={COPY_PROMPT_LABEL}
                              />
                              {activeDecide.id !== 'seed' && (
                                <p className="dim small done-payoff">{DECIDE_PAYOFF_NOTE}</p>
                              )}
                            </FirstActions>
                          )
                        })()
                      )}
                      {/* #3428/#2937 (lane B3, review cycle 3 P2-8): the poll
                          backs off after consecutive failures; past its threshold
                          the live-update promise can no longer be kept, so say so
                          quietly instead of leaving the screen asserting it.
                          ⛔ #14907 wave 3: gated to the BUILD fork — it is that
                          arm's standing promise (see above) and the only one left.
                          The self fork makes no live-update claim at all now. */}
                      {!serverHarnessConnected && isBuildFork && (
                        <p className="dim small" role="status" style={{ margin: '0.9rem 0 0', lineHeight: 1.6 }}>
                          {wizardConnectPollStalled
                            ? "We haven't been able to check for your connection for a moment — we'll keep trying. If this persists, reload the page."
                            : ''}
                        </p>
                      )}
                    </div>
                  )}
                </div>
                {/* ⛔ ARCHIVED — #1997 (W1): the legacy #1643 wizard render
                    (harness chooser → memory sources → skills → seed → done).
                    NEVER rendered while LEGACY_WIZARD_ARCHIVED is false — the
                    A0 gate's rollback path restores it by re-enabling this
                    gate + the welcomeOriented pre-card (epic §8). DE2E-1: the
                    archived-not-deleted assertion greps this marker + the
                    legacy wizardSteps labels. #4335 intentionally updated the
                    welcome plan-chooser CTA here (honest disabled state), so
                    the block is no longer byte-identical end-to-end; the
                    line-count canary in overview.test.js is kept in sync. */}
                {LEGACY_WIZARD_ARCHIVED && welcomeOriented && (
                <div className="wizard">
                  <div className="wizard-progress">
                    {wizardSteps.map((s, i) => (
                      <span key={s} className={'wizard-step' + (i === wizardStep ? ' active' : (i < wizardStep ? ' done' : ''))} />
                    ))}
                  </div>
                  <p className="wizard-title">{wizardSteps[wizardStep]}</p>
                  <p className="wizard-sub" style={{ marginBottom: '1rem' }}>
                    {wizardStep === 0 ? 'Pick your tool — the setup command connects the MCP server and installs the skills in one copy.'
                      : wizardStep === 1 ? 'Choose what Tortoise should remember — all off by default; you can change this any time.'
                      : wizardStep === 2 ? 'These are the two skills your setup command installs — what they do, and when your agent uses them.'
                      : wizardStep === 3 ? 'Add yourself and your project as the first objects on your graph.'
                      : 'Welcome to Tortoise — your graph is live.'}
                  </p>

                  {wizardStep === 0 && (
                    <div className="harness">
                      <div className="harness-tabs">
                        {HARNESS_ORDER.map((h) => (
                          <button key={h} type="button"
                            className={'harness-tab' + ((wizardHarness || 'claude') === h ? ' active' : '')}
                            onClick={() => { setWizardHarness(h); setWizardCopied(''); setCopiedStep('') }}>
                            {HARNESS_NAMES[h]}
                          </button>
                        ))}
                      </div>
                      {(!harnessKey && !HARNESS_OAUTH.includes(wizardHarness)) ? (
                        // #1831 P2-1: no key after a recoverable mint
                        // failure (#1830) — never emit `Bearer ` with an
                        // empty key. Fall back to a create-a-key message.
                        // #1701: OAuth harnesses (chatgpt) are key-satisfied
                        // — they skip this gate even with no tt_ key.
                        <>
                          <p className="dim" style={{ margin: '0.9rem 0 0', lineHeight: 1.6 }}>
                            The setup command embeds your API key — create one
                            first on the API Keys tab, then come back here to
                            finish setup.
                          </p>
                          <div className="wizard-nav">
                            <button type="button" className="ghost" onClick={() => setWelcomeOriented(false)}>← Back</button>
                            <div className="wizard-nav-actions">
                              <button type="button" className="ghost" onClick={() => { window.history.replaceState({}, '', '#/keys'); setWelcomeMode(false); setTab('keys'); finishWelcomeLoads('keys') }}>Go to API Keys →</button>
                            </div>
                          </div>
                        </>
                      ) : (
                        <>
                      {HARNESS_STEPS(wizardHarness || 'claude', harnessKey) && (
                        <ol className="harness-steps" style={{ margin: '0.9rem 0 0.25rem 1.1rem', padding: 0, lineHeight: 1.7 }}>
                          {HARNESS_STEPS(wizardHarness || 'claude', harnessKey).map((s, i) => (
                            <li key={i} style={{ marginBottom: '0.35rem', fontSize: 14, color: 'var(--text,#e2e8f0)' }}>
                              {typeof s === 'string' ? s : (
                                <>
                                  <span>{s.label}</span>{' '}
                                  <code style={{ padding: '2px 6px', background: 'var(--surface,#0d1a2d)', border: '1px solid var(--border,#1e293b)', borderRadius: 5, fontSize: 13 }}>{s.code}</code>{' '}
                                  {s.copy && (
                                    <button type="button" className="ghost small" onClick={() => wizardCopyStep(s.copy)}>
                                      {copiedStep === s.copy ? 'Copied ✓' : (copiedStep === copyFailedKey(s.copy) ? 'Copy failed' : 'Copy')}
                                    </button>
                                  )}
                                </>
                              )}
                            </li>
                          ))}
                        </ol>
                      )}
                      {HARNESS_INTRO[wizardHarness || 'claude'] && (
                        <p className="dim small" style={{ margin: '0.9rem 0 0', lineHeight: 1.6 }}>
                          {HARNESS_INTRO[wizardHarness || 'claude']}
                        </p>
                      )}
                      <pre className="snippet" style={{ marginTop: '0.75rem' }}>
                        {HARNESS_INSTALL[wizardHarness || 'claude'](harnessKey)}
                        {HARNESS_SKILLS(wizardHarness || 'claude')}
                        {welcomeKey && !HARNESS_SKILLLESS.includes(wizardHarness || 'claude') && !HARNESS_SKILLS_IN_PROMPT.includes(wizardHarness || 'claude') && !HARNESS_SKILLS_IN_STEPS.includes(wizardHarness || 'claude') ? ('\n\n' + HARNESS_PERSIST(harnessKey)) : ''}
                      </pre>
                      <div className="wizard-nav">
                        <button type="button" className="ghost" onClick={() => setWelcomeOriented(false)}>← Back</button>
                        <div className="wizard-nav-actions">
                          <button type="button" className={wizardCopied === 'harness' ? 'ghost' : 'btn-primary'}
                            onClick={() => wizardCopy(HARNESS_INSTALL[wizardHarness || 'claude'](harnessKey) + HARNESS_SKILLS(wizardHarness || 'claude') + (welcomeKey && !HARNESS_SKILLLESS.includes(wizardHarness || 'claude') && !HARNESS_SKILLS_IN_PROMPT.includes(wizardHarness || 'claude') && !HARNESS_SKILLS_IN_STEPS.includes(wizardHarness || 'claude') ? ('\n\n' + HARNESS_PERSIST(harnessKey)) : ''), 'harness')}>
                            {wizardCopied === 'harness' ? 'Copied ✓' : (wizardCopied === COPY_FAILED ? 'Copy failed' : (HARNESS_COPY_LABEL[wizardHarness || 'claude'] || 'Copy setup'))}
                          </button>
                          {wizardCopied === 'harness' && (
                            <button type="button" className="btn-primary" onClick={() => setWizardStep(1)}>{HARNESS_CONTINUE_LABEL[wizardHarness || 'claude'] || "I've set it up — Continue →"}</button>
                          )}
                          <button type="button" className="ghost" onClick={() => setWizardStep(1)}>Skip for now</button>
                        </div>
                      </div>
                        </>
                      )}
                    </div>
                  )}

                  {wizardStep === 2 && (
                    <div className="skills">
                      <p className="dim" style={{ marginBottom: '0.9rem' }}>
                        The setup command in the first step installs these two — here's
                        what they do and when your agent uses them.
                      </p>
                      <div className="skill-row">
                        <strong>how-to-use-tortoise</strong>
                        <span className="dim small">the passive skill — your agent loads it automatically for every graph read/write: points, operators, relevance modifiers, NAND edges, supersede, annotate. Nothing to invoke.</span>
                      </div>
                      <div className="skill-row">
                        <strong>tortoise-decide</strong>
                        <span className="dim small">the invoke skill — run it when you make a decision: it weighs options against the graph\'s state and records the reasoning as Events.</span>
                      </div>
                      <div className="wizard-nav">
                        <button type="button" className="ghost" onClick={() => setWizardStep(wizardStep - 1)}>← Back</button>
                        <div className="wizard-nav-actions">
                          <button type="button" className="btn-primary" onClick={() => setWizardStep(3)}>Next</button>
                        </div>
                      </div>
                    </div>
                  )}

                  {wizardStep === 1 && (
                    <div className="memory-sources">
                      {/* ⛔ #14918 review cycle 6: this mount declared NO
                          `surface`, so it inherited the fail-closed default
                          (`DEMAND_SURFACE_WIZARD`) — and #14907's two wizard
                          exclusions then applied to it: `gridExclude` dropped
                          the `agent_sessions` recording tile and the
                          `surface !== DEMAND_SURFACE_WIZARD` gate suppressed
                          the sessions panel, the per-harness status cards and
                          the extract switch. The ARCHIVED A0 rollback tree has
                          no block-4 recording switch, so it was left with no
                          recording control anywhere while still passing an
                          `onToggleSessions` nothing could reach. It is not the
                          guided wizard's data-sources step — it renders the
                          full presentation — so declaring SETTINGS here is
                          truthful, not merely convenient. */}
                      <MemorySources
                        state={onboarding}
                        surface={DEMAND_SURFACE_SETTINGS}
                        loading={onboardingLoading}
                        wizardHarness={wizardHarness}
                        github={wizardGithub}
                        issuesWantOn={issuesWantOn}
                        docsWantOn={docsWantOn}
                        indexJob={indexJob}
                        docsJob={docsJob}
                        memoryBusy={memoryBusy}
                        memoryErrors={memoryErrors}
                        onToggleIssues={toggleIssues}
                        onToggleDocs={toggleDocs}
                        onToggleSessions={toggleSessionRecording}
                        onConnectGithub={wizardConnectGithub}
                        onIndexDocs={indexDocs}
                        onReindexGithub={reindexGithub}
                        reposList={reposList}
                        reposLoaded={reposLoaded}
                        reposLoadFailed={reposLoadFailed}
                        branchLists={branchLists}
                        docsScope={docsScope}
                        issuesScope={issuesScope}
                        onDocsScopeChange={handleDocsScopeChange}
                        onIssuesScopeChange={handleIssuesScopeChange}
                        onLoadBranches={loadBranches}
                      />
                      <div className="wizard-nav">
                        <button type="button" className="ghost" onClick={() => setWizardStep(wizardStep - 1)}>← Back</button>
                        <div className="wizard-nav-actions">
                          {!wizardGithub.connected && wizardGithub.busy && (
                            <button type="button" className="ghost" onClick={() => { stopGithubPoll(); setWizardGithub((g) => ({ ...g, busy: false })) }}>Cancel</button>
                          )}
                          <button type="button" className="ghost" onClick={() => setWizardStep(2)}>Skip →</button>
                        </div>
                      </div>
                    </div>
                  )}

                  {wizardStep === 3 && (
                    <div className="seed">
                      {wizardSeedDone ? (
                        <p className="dim">Your graph is live — it starts with you and your project, and the statement connecting them.</p>
                      ) : (
                        <>
                          <p className="dim" style={{ marginBottom: '0.9rem' }}>
                            Your graph starts with two objects: you (the subject) and your
                            project. We've prefilled them — adjust or keep as they are.
                          </p>
                          <div className="seed-fields" style={{ display: 'flex', flexDirection: 'column', gap: '0.75rem', marginBottom: '1rem' }}>
                            <label className="small" style={{ display: 'flex', flexDirection: 'column', gap: '0.3rem' }}>
                              <span className="dim small">Your name</span>
                              <input
                                value={wizardSubject}
                                onChange={(e) => setWizardSubject(e.target.value)}
                                placeholder="e.g. daniel"
                                aria-label="Your name (subject)"
                                style={{ padding: '0.5rem 0.7rem', background: 'var(--surface,#0d1a2d)', border: '1px solid var(--border,#1e293b)', borderRadius: 8, fontSize: 14 }}
                              />
                            </label>
                            <label className="small" style={{ display: 'flex', flexDirection: 'column', gap: '0.3rem' }}>
                              <span className="dim small">Project name</span>
                              <input
                                value={wizardProject}
                                onChange={(e) => setWizardProject(e.target.value)}
                                placeholder="e.g. tortoise"
                                aria-label="Project name"
                                style={{ padding: '0.5rem 0.7rem', background: 'var(--surface,#0d1a2d)', border: '1px solid var(--border,#1e293b)', borderRadius: 8, fontSize: 14 }}
                              />
                            </label>
                          </div>
                          <p className="dim small">Seeding adds: your subject, the project object (in progress), and a statement connecting them.</p>
                        </>
                      )}
                      {wizardSeedError && (
                        <p className="error" role="alert" style={{ marginBottom: '0.9rem' }}>
                          {wizardSeedError}
                        </p>
                      )}
                      <div className="wizard-nav">
                        <button type="button" className="ghost" onClick={() => setWizardStep(wizardStep - 1)}>← Back</button>
                        <div className="wizard-nav-actions">
                          <button type="button" className="btn-primary" onClick={wizardSeedGraph} disabled={wizardSeeding || wizardSeedDone}>
                            {wizardSeeding ? 'Seeding…' : (wizardSeedDone ? 'Seeded ✓' : 'Seed my graph')}
                          </button>
                          <button type="button" className="ghost" onClick={() => setWizardStep(4)}>
                            {wizardSeedDone ? 'Finish' : 'Skip →'}
                          </button>
                        </div>
                      </div>
                    </div>
                  )}

                  {wizardStep === 4 && (
                    <div className="done">
                      <p className="dim">Welcome to Tortoise — your graph is live and your decisions are being recorded. Once you install the tools, your agent knows how to use them.</p>
                      <div className="wizard-nav">
                        <button type="button" className="ghost" onClick={() => setWizardStep(3)}>← Back</button>
                      </div>
                      <div className="wizard-actions">
                        <button type="button" className="btn-primary" onClick={wizardComplete}>Open my dashboard →</button>
                        <a className="ghost" href={SDK_DOCS_HREF} target="_blank" rel="noreferrer">Read the docs</a>
                      </div>
                      {welcomeKey && team && (
                        <div className="welcome-plans" style={{ marginTop: '1.5rem', paddingTop: '1.25rem', borderTop: '1px solid var(--border,#1e293b)' }}>
                          <h2 style={{ fontFamily: 'var(--serif, Georgia, serif)', fontWeight: 400, fontSize: 20, marginBottom: '0.4rem' }}>Choose your plan</h2>
                          <p className="dim" style={{ marginBottom: '0.9rem' }}>
                            You're on the free plan — no card needed. Upgrade any time as you grow.
                          </p>
                          <div className="plans-grid">
                            {planOptions().map((p) => {
                              const hasPrice = Boolean(team.checkout_price_ids?.[p.tier])
                              return (
                                <div key={p.tier} className={`plan-card${p.tier === 'free' ? ' current' : ''}`}>
                                  <div className="plan-card-head">
                                    <strong>{p.label}</strong>
                                    {p.tier === 'free' && <span className="tier-badge" style={{ fontSize: 10, padding: '1px 8px' }}>Default</span>}
                                  </div>
                                  <div className="plan-price">
                                    {p.price === 0 ? '$0' : `$${p.price}`}<span className="dim small">/mo</span>
                                  </div>
                                  <ul className="plan-limits">
                                    {p.limits.map((l) => <li key={l}>{l}</li>)}
                                  </ul>
                                  {p.tier === 'free' ? (
                                    // #1856: same as the header "Open my dashboard →" button — this
                                    // first-timer exit (completeLogin never runs) must still fire
                                    // finishWelcomeLoads() or currentOrgId/teams/apiKey stay unset
                                    // (account blob "No team", Members "Loading…" forever). The plans
                                    // block only renders with welcomeKey set, so it reads the revealed
                                    // key. Fire-and-forget: finishWelcomeLoads never rejects.
                                    <button
                                      className="btn-primary"
                                      onClick={() => { window.clearTimeout(checkoutResetTimerRef.current); setCheckoutPending(false); window.history.replaceState({}, '', '#/keys'); setWelcomeMode(false); setTab('keys'); finishWelcomeLoads('keys') }}
                                    >
                                      Start free
                                    </button>
                                  ) : (
                                    <>
                                      <UpgradeCta priceId={hasPrice ? team.checkout_price_ids[p.tier] : ''} anyConfigured={Object.keys(team.checkout_price_ids || {}).length > 0} onUpgrade={() => upgradeToPrice(team.checkout_price_ids[p.tier])} pending={checkoutPending} block />
                                      <a className="ghost small" href={COMPARE_PLANS_URL} target="_blank" rel="noreferrer">Compare plans</a>
                                    </>
                                  )}
                                </div>
                              )
                            })}
                          </div>
                        </div>
                      )}
                    </div>
                  )}
                </div>
                )}
              </>
            )}
          </div>
        </main>
      </div>
    )
  }

  const dashboardKeyLoginNode = (team && !team.anon && isOwnerAdmin && authMode === 'session') ? (
    <div className="toggle-row">
      <button
        className="switch"
        role="switch"
        aria-checked={team.dashboard_key_login !== false}
        data-on={team.dashboard_key_login !== false}
        onClick={toggleDashboardKeyLogin}
        disabled={toggleBusy}
        aria-label="API key dashboard login"
      />
      <div className="toggle-body">
        <h4>
          API key dashboard login{' '}
          {team.dashboard_key_login !== false && <span style={{ color: 'var(--accent,#06b6d4)' }}>(recommended: disable)</span>}
          {team.dashboard_key_login === false && <span style={{ color: 'var(--green,#4ade80)' }}>disabled ✓</span>}
        </h4>
        {team.dashboard_key_login !== false && (
          <p>
            We recommend disabling your API key as a dashboard sign-in
            method. The key stays valid for graph operations — managing
            keys, restoring backups, and billing will require your
            GitHub/Google sign-in instead.
          </p>
        )}
        {team.dashboard_key_login === false && (
          <p>
            Your API key can no longer sign in to this dashboard. It
            still works for graph operations (SDK, CLI, MCP).
          </p>
        )}
        {toggleError && <p className="error" role="alert">{toggleError}</p>}
      </div>
    </div>
  ) : null

  const billingContent = team ? (
    <section className="billing">
      <div className="row">
        <h2>Billing — {currentOrgName || 'this organization'}</h2>
        {teams.length > 1 && (
          <select
            className="billing-team-select"
            aria-label="Billing organization"
            value={currentOrgId || ''}
            onChange={(e) => { switchTeam(e.target.value); setTab('billing') }}
          >
            {teams.map((t) => (
              <option key={t.org_id} value={t.org_id}>{t.org_name}</option>
            ))}
          </select>
        )}
        {canManageSubscription && (
          <button className="tier-badge tier-manage" onClick={manageBilling} disabled={billingPending}>
            {billingPending ? 'Opening portal…' : 'Manage subscription'}
          </button>
        )}
      </div>

      <div className="card" style={{ marginBottom: 24 }}>
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '0.5rem' }}>
          <div>
            <span className="tier-badge">{(TIER_LABELS[team.tier] || team.tier || 'free')} plan</span>
            {team.subscription_status && (
              <span className="dim small" style={{ marginLeft: '0.5rem' }}>
                {STATUS_LABELS[team.subscription_status] || team.subscription_status}
              </span>
            )}
          </div>
          {team.customer_email && <span className="dim small">Billing: {team.customer_email}</span>}
        </div>
        <div className="cards" style={{ marginTop: 12, marginBottom: 0 }}>
          <div className="card"><div className="card-val">{ingestState ? ingestState.text : '—'}</div><div className="card-label">Ingest tokens</div></div>
          <div className="card"><div className="card-val">{storageState ? storageState.text : '—'}</div><div className="card-label">{storageState ? storageState.caption : 'Storage'}</div></div>
          <div className="card"><div className="card-val">{recallState ? recallState.text : '—'}</div><div className="card-label">{recallState ? recallState.caption : 'Accelerated recall'}</div></div>
          <div className="card"><div className="card-val">{team.graph_ready === false ? '—' : (team.point_count ?? 0)}</div><div className="card-label">Memories</div></div>
          <div className="card"><div className="card-val">{team.max_graphs == null ? '∞' : team.max_graphs}</div><div className="card-label">Graphs</div></div>
          <div className="card"><div className="card-val">{team.max_users == null ? '∞' : team.max_users}</div><div className="card-label">Collaborators</div></div>
        </div>
        {ingestState && ingestState.measured && ingestState.max > 0 && (
          <div style={{ marginTop: 10 }}>
            <div style={{ background: 'var(--surface-hover, rgba(255,255,255,0.06))', borderRadius: 6, height: 8, overflow: 'hidden' }}>
              <div style={{ width: `${ingestState.pct}%`, background: nodeBarColor(ingestState.level), height: '100%' }} />
            </div>
            <p className="dim small" style={{ marginTop: 6 }}>{ingestState.pct}% of ingest tokens</p>
          </div>
        )}
        {storageState && storageState.measured && storageState.max > 0 && (
          <div style={{ marginTop: 10 }}>
            <div style={{ background: 'var(--surface-hover, rgba(255,255,255,0.06))', borderRadius: 6, height: 8, overflow: 'hidden' }}>
              <div style={{ width: `${storageState.pct}%`, background: nodeBarColor(storageState.level), height: '100%' }} />
            </div>
            <p className="dim small" style={{ marginTop: 6 }}>{storageState.pct}% of storage</p>
          </div>
        )}
        {recallState && recallState.measured && recallState.max > 0 && (
          <div style={{ marginTop: 10 }}>
            <div style={{ background: 'var(--surface-hover, rgba(255,255,255,0.06))', borderRadius: 6, height: 8, overflow: 'hidden' }}>
              <div style={{ width: `${recallState.pct}%`, background: nodeBarColor(recallState.level), height: '100%' }} />
            </div>
            <p className="dim small" style={{ marginTop: 6 }}>{recallState.pct}% of accelerated recall</p>
            {recallHint && (
              <p className="dim small" style={{ marginTop: 4 }}>
                {recallHint}{' '}
                {canManageSubscription ? (
                  <button type="button" className="ghost small" onClick={manageBilling} disabled={billingPending}>
                    {billingPending ? 'Opening portal…' : 'Manage subscription'}
                  </button>
                ) : nodeNext ? (
                  <button type="button" className="ghost small" onClick={() => upgradeToPrice(team.checkout_price_ids[nodeNext.tier])} disabled={checkoutPending}>
                    {checkoutPending ? 'Opening checkout…' : `Upgrade to ${nodeNext.label}`}
                  </button>
                ) : null}
              </p>
            )}
          </div>
        )}
        {hasActiveSubscription && (
          <p className="dim small" style={{ marginTop: 8 }}>
            Changes to your plan (upgrade, downgrade, cancel, invoices) go through the Stripe customer portal.
          </p>
        )}
      </div>

      <div className="row" style={{ alignItems: 'baseline', marginBottom: 10 }}>
        <h3 style={{ fontSize: 15, marginBottom: 0 }}>Plans</h3>
        <a className="ghost small" href={COMPARE_PLANS_URL} target="_blank" rel="noreferrer">Compare plans</a>
      </div>
      <p className="dim small" style={{ marginBottom: 10 }}>
        Every account includes <strong>one free organization</strong>. A second organization
        needs its own paid subscription — start one from the account menu&apos;s
        “+ Create new organization”.
      </p>
      {billingNotice && (
        <p className="dim small" role="status" style={{ marginBottom: 10 }}>
          {billingNotice}{' '}
          <button type="button" className="ghost small" onClick={() => setBillingNotice('')}>Dismiss</button>
        </p>
      )}
      <div className="plans-grid">
        {planOptions().map((p) => {
          const current = p.tier === team.tier
          const hasPrice = Boolean(team.checkout_price_ids?.[p.tier])
          return (
            <div key={p.tier} className={`plan-card${current ? ' current' : ''}`}>
              <div className="plan-card-head">
                <strong>{p.label}</strong>
                {p.popular && !current && <span className="dim small">popular</span>}
                {current && <span className="tier-badge" style={{ fontSize: 10, padding: '1px 8px' }}>Current plan</span>}
              </div>
              <div className="plan-price">
                {p.price === 0 ? '$0' : `$${p.price}`}<span className="dim small">/mo</span>
              </div>
              <ul className="plan-limits">
                {p.limits.map((l) => <li key={l}>{l}</li>)}
              </ul>
              {p.overageLine && (
                <p className="dim small" style={{ marginTop: 6 }}>{p.overageLine}</p>
              )}
              {current ? null : canManageSubscription ? (
                <button className="ghost" onClick={manageBilling} disabled={billingPending}>
                  {billingPending ? 'Opening portal…' : 'Manage subscription'}
                </button>
              ) : p.tier === 'free' ? (
                <button className="ghost" disabled title="The free plan needs no checkout">Free — no card needed</button>
              ) : (
                <UpgradeCta priceId={hasPrice ? team.checkout_price_ids[p.tier] : ''} anyConfigured={Object.keys(team.checkout_price_ids || {}).length > 0} onUpgrade={() => upgradeToPrice(team.checkout_price_ids[p.tier])} pending={checkoutPending} className="btn-primary" block />
              )}
            </div>
          )
        })}
      </div>
    </section>
  ) : null

  return (
    <div className="app">
      {banner && (
        <div className="banner" style={{ background: 'var(--surface,#0d1a2d)', borderBottom: '1px solid var(--border,#1e293b)', color: 'var(--green,#4ade80)', padding: '0.6rem 1.5rem', fontSize: 13, display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
          <span>{banner}</span>
          <div style={{ display: 'flex', gap: '0.5rem', alignItems: 'center' }}>
            {/* #1831 P2-3: one-click self-heal — after the user revokes an
                old key on the API Keys tab, Retry re-mounts and re-mints. */}
            <button className="ghost small" onClick={() => window.location.reload()}>Try again</button>
            <button className="ghost small" onClick={() => setBanner('')} aria-label="Dismiss">✕</button>
          </div>
        </div>
      )}
      {tab !== 'profile' && bannerShow(identityInv, { anon: team && team.anon, dismissed: recoveryDismissed }) && (
        <RecoveryBanner
          inv={identityInv}
          onCta={() => setTab('profile')}
          onDismiss={() => {
            try { localStorage.setItem('tt_recovery_dismissed', '1') } catch { /* best-effort */ }
            setRecoveryDismissed(true)
          }}
          onResend={handleResend}
          resendBusy={profileBusy === 'resend'}
        />
      )}
      {claimError && (
        // #1511 (code-review r2, P2): a failed claim with a valid session
        // lands on the authed shell — the error must be visible, and the
        // claim state stripped so a reload doesn't silently re-claim.
        <div className="banner" style={{ background: 'rgba(248,113,113,0.1)', borderBottom: '1px solid rgba(248,113,113,0.3)', color: 'var(--red,#f87171)', padding: '0.6rem 1.5rem', fontSize: 13, display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
          <span role="alert">{claimError}</span>
          <button className="ghost small" onClick={() => { setClaimError(''); try { sessionStorage.removeItem(CLAIM_KEY_STORAGE) } catch { /* best-effort */ } window.history.replaceState({}, '', window.location.pathname) }} aria-label="Dismiss">✕</button>
        </div>
      )}
      <header className="dash-header">
        <div className="logo">Tortoise</div>
        <nav ref={navRef} className={navFadesRight ? 'nav-fade-right' : undefined} aria-label="Primary navigation">
          {TOP_NAV_TABS.map((item) => (
            <button
              key={item.id}
              className={tab === item.id ? 'active' : ''}
              data-tab={item.dataTab}
              onClick={() => {
                goTab(item.id)
                if (item.id !== 'map') {
                  setSelectedSessionId(null)
                  setSessionDetail(null)
                }
              }}
            >
              {item.label}
            </button>
          ))}
        </nav>
        {/* #2332: the right-side controls (Setup + account blob) are one
            atomic cluster — the CSS keeps them grouped at every width and
            never lets them scatter onto separate wrapped rows. */}
        <div className="header-cluster">
        {/* #1689: always-visible — OUTSIDE the nav; reopens the wizard.
            (The nav wraps via flex-wrap on narrow windows since #1874, so
            Setup is no longer displaced by nav overflow.)
            #2005 (W9): the reopen DERIVES its entry step (openResumeWizard) —
            it used to hardcode step 0, which is #2327's restart. */}
        <button className="ghost small setup-header" onClick={openResumeWizard}>Setup</button>
        {/* #14686: the notifications bell. It carries the alert feed that used to
            render as banner blocks above the overview grid, and it is ALWAYS
            mounted — a control that appears only when there is something to say
            is a control the reader cannot learn. The panel owns the ledger,
            snooze, dismiss and the detail view; the state it persists is keyed by
            the pair below (per user, per Organization). */}
        <NotificationBell
          alerts={alerts}
          scanSaturated={alertsSaturated}
          unavailable={alertsUnavailable}
          feedLoaded={alertsLoaded}
          feedRequested={alertsRequested}
          feedUnstarted={alertsUnstarted}
          userId={sessionMetaRef.current?.id || sessionMetaRef.current?.email || ''}
          orgId={currentOrgId || ''}
          canAcknowledge={isOwnerAdmin}
          onAcknowledge={acknowledgeAlert}
          ackPending={ackPending}
          ackError={ackError}
        />
        {/* #1148-ux + #1874: account blob — GitHub/Vercel/Linear pattern:
            the avatar menu is the personal-account surface (identity block
            + Profile entry + workspace switch + Log out); the trigger shows
            the current workspace name. Replaces the bare team <select>
            (which read as "No team" and gave no account context). */}
        <div className="account-blob" ref={accountBlobRef}>
          <button
            className="account-blob-btn"
            ref={accountBlobBtnRef}
            onClick={() => {
              const opening = !accountMenuOpen
              setAccountMenuOpen(opening)
              if (opening) loadPendingInvites()  // #1875: refresh on open
            }}
            onKeyDown={(e) => { if (e.key === 'Escape') setAccountMenuOpen(false) }}
            aria-expanded={accountMenuOpen}
            aria-label={`Account menu — ${currentOrgName || 'No organization'}`}
          >
            <span className="account-avatar" aria-hidden="true">
              {(currentOrgName || 'O').charAt(0).toUpperCase()}
            </span>
            <span className="account-name">{currentOrgName || 'No organization'}</span>
            <span className="account-chevron" aria-hidden="true">▾</span>
          </button>
          <ReauthDialog
        open={reauthDialogVisible}
        dialogRef={reauthDialogRef}
        busy={reauthBusy}
        error={reauthError}
        reason={reauthReason}
        providers={(identityInv && identityInv.methods || []).map((x) => x.provider)}
        passwordMode={reauthPasswordMode}
        identityLoading={identityLoading}
        identityError={identityError}
        onRetryIdentity={fetchIdentity}
        onClose={() => {
          const pendingExport = pendingReauthRef.current?.exportSpec || null
          closeReauth()
          pendingReauthRef.current = null
          setReauthPasswordMode(false)
          setReauthReason('')
          if (pendingExport) {
            setExportDialog((prev) => ({
              ...prev,
              open: true,
              orgId: pendingExport.orgId || prev.orgId || '',
              orgName: pendingExport.orgName || prev.orgName || '',
              graphId: pendingExport.graphId || null,
              graphName: pendingExport.graphName || '',
              format: pendingExport.format || 'tortoise',
              liveOnly: Boolean(pendingExport.liveOnly),
              excludeEpisodic: Boolean(pendingExport.excludeEpisodic),
              busy: false,
              error: '',
            }))
          }
        }}
        onPassword={handleReauthPassword}
        onProvider={handleReauthProvider}
      />
      {/* #api-keys-ux: key creation modal — form stage (name + expiry) transitions to done stage (show key once + copy) */}
      {keyModalOpen && (
        <div className="modal-backdrop" onClick={() => { if (!keyModalBusy) dismissKeyModal() }}>
          <div className="modal key-create-modal" role="dialog" aria-modal="true" aria-label="Create API key"
               ref={keyModalDialogRef}
               tabIndex={-1}
               onClick={(e) => e.stopPropagation()}
               onKeyDown={(e) => {
                 // #8670: APG modal containment, same pair as the #2577 dialogs
                 // — Tab/Shift+Tab wrap at the boundary (keyboard) on top of the
                 // `inert` background (accessibility tree + tab order). Escape
                 // is new here: the dialog announces modality, so it owes a
                 // keyboard exit that the busy guard still respects.
                 if (e.key === 'Tab') { if (containTabFocus(e.currentTarget, { shiftKey: e.shiftKey })) e.preventDefault() }
                 else if (e.key === 'Escape' && !keyModalBusy) dismissKeyModal()
               }}>
            {/* #4330 (review P2): the reveal is an OPT-IN stage. `newKeyReveal`
                is the ONLY gate — the done stage renders iff a live non-empty
                key exists, and every other state (including a team switch or
                logout that nulls `newKey` mid-reveal) falls back to the form
                instead of a content-free dialog. This replaces a bare
                `keyModalStage === 'done'` gate that could render nothing. */}
            {!newKeyReveal && (
              <>
                <h2>Create new API key</h2>
                {keysLoaded && allowanceLine(team, keys) && (
                  <p className="dim small" data-key-allowance>{allowanceLine(team, keys)}</p>
                )}
                <div className="inline-form" style={{ marginTop: 8 }}>
                  <input
                    placeholder="Name (e.g. CI, staging)"
                    aria-label="New key name"
                    autoFocus
                    value={newKeyName}
                    maxLength={64}
                    onChange={(e) => setNewKeyName(e.target.value)}
                    onKeyDown={(e) => e.key === 'Enter' && !keyModalBusy && validateApiKeyMatrix(newKeyMatrix, graphs).ok && !(newKeyExpiryPreset === 'custom' && !expiryDaysFromDate(newKeyExpiryDate)) && (async () => { setKeyModalBusy(true); setKeyModalStage('form'); const mk = await createKey(); setKeyModalBusy(false); if (mk) setKeyModalStage('done') })()}
                  />
                  <select
                    aria-label="Expiry"
                    value={newKeyExpiryPreset}
                    onChange={(e) => setNewKeyExpiryPreset(e.target.value)}
                  >
                    {KEY_EXPIRY_PRESETS.map((p) => (
                      <option key={p.id} value={p.id}>{p.label}</option>
                    ))}
                  </select>
                  {newKeyExpiryPreset === 'custom' && (
                    <input
                      type="date"
                      aria-label="Custom expiry date"
                      value={newKeyExpiryDate}
                      min={new Date(Date.now() + _MS_PER_DAY).toISOString().slice(0, 10)}
                      max={new Date(Date.now() + KEY_MAX_EXPIRY_DAYS * _MS_PER_DAY).toISOString().slice(0, 10)}
                      onChange={(e) => setNewKeyExpiryDate(e.target.value)}
                    />
                  )}
                </div>
                <div className="key-create-matrix" style={{ marginTop: 12 }}>
                  <PermissionMatrix
                    value={newKeyMatrix}
                    onChange={setNewKeyMatrix}
                    graphs={graphs}
                    advanced={false}
                    allowAllGraphs
                    disabled={keyModalBusy}
                    ariaLabel="New API key permissions"
                    idPrefix="new-key-pm"
                  />
                  {!validateApiKeyMatrix(newKeyMatrix, graphs).ok && (
                    <p className="error small" role="alert" style={{ marginTop: 6 }}>
                      {validateApiKeyMatrix(newKeyMatrix, graphs).error}
                    </p>
                  )}
                </div>
                <div className="new-key-actions">
                  {/* #4330 (review cycle 2, P2): Cancel routes through the same
                      guarded dismiss as the backdrop/Done, so it clears the
                      reveal feedback AND the dialog's cap notice. Safe here:
                      Cancel only renders in the form stage, where no key
                      exists, so no confirm is raised. */}
                  <button className="ghost" onClick={dismissKeyModal} disabled={keyModalBusy}>Cancel</button>
                  <button
                    onClick={async () => { setKeyModalBusy(true); const mk = await createKey(); setKeyModalBusy(false); if (mk) setKeyModalStage('done') }}
                    disabled={keyModalBusy || !validateApiKeyMatrix(newKeyMatrix, graphs).ok || (newKeyExpiryPreset === 'custom' && !expiryDaysFromDate(newKeyExpiryDate))}
                  >{keyModalBusy ? 'Creating…' : 'Create key'}</button>
                </div>
                {/* #4330: the failure reason must render INSIDE the modal. A
                    cap 402 puts its message on `capNotice` (not `error`), and
                    the tab-level notice sits behind this dialog — so without
                    this the user saw a silent form → empty reveal. */}
                {keyModalCapNotice && <CapNotice text={keyModalCapNotice} team={team} route={nudgeRoute(team)} checkoutPending={checkoutPending} billingPending={billingPending} onUpgrade={upgradeToPrice} onManage={manageBilling} />}
                {error && <p className="error" role="alert" style={{ marginTop: 8 }}>{errorMessage(error)}</p>}
              </>
            )}
            {/* #4330: the reveal renders the live key only — `newKeyReveal` is
                derived so a falsy/empty `newKey` can never render the empty
                `.key-value` box the owner reported (nor hand `null` to the
                clipboard). */}
            {newKeyReveal && (
              <>
                <h2>New API key</h2>
                <p className="dim">Copy this key now — it is shown once only.</p>
                <code className="key-value">{newKeyReveal}</code>
                {/* #9660 polish: `key-expiry` makes the lifetime its own line —
                    inline it shared a line with the key box and read as part of
                    the key (see index.css's .key-expiry rule). */}
                {newKeyExpiresAt ? (
                  <span className="dim key-expiry">expires {fmtExpiryDate(newKeyExpiresAt)}</span>
                ) : (
                  <span className="dim key-expiry">never expires</span>
                )}
                <div className="new-key-actions">
                  <button onClick={copyNewKey}>{keyCopied ? 'Copied ✓' : 'Copy'}</button>
                  <button className="ghost" onClick={dismissKeyModal}>Done</button>
                </div>
                <span className="sr-only" role="status" aria-live="polite">{keyCopied ? 'Copied to clipboard' : ''}</span>
                {keyCopyFailed && (
                  <p className="error" role="alert" style={{ marginTop: 8 }}>
                    Your browser blocked the clipboard — the key is selected above; press ⌘/Ctrl-C to copy it.
                  </p>
                )}
              </>
            )}
          </div>
        </div>
      )}
      {accountMenuOpen && (
            /* P2-1 (a11y, cycle-2): drop role=menu/menuitem — the full APG
               menu pattern (arrow-key roving focus) isn't implemented, and a
               declared menu contract without arrow nav is worse than none.
               Disclosure pattern: labeled group + plain buttons (needs no
               arrow-key handling; Tab + Enter work natively). */
            <div className="account-menu" role="group" aria-label="Account actions">
              <div className="account-menu-section">
                <div className="account-menu-label">Personal Account</div>
              {/* #1874: identity block — the PERSON. Session: display_name →
                  email-prefix fallback (pattern main.jsx:1227). Team-name
                  fallback is DEFENSIVE — the menu never renders without a
                  session in the current architecture (no-session → /auth,
                  anon → Protect screen). */}
              <div className="account-identity" role="group" aria-label="Account identity">
                <span className="account-avatar" aria-hidden="true">
                  {(sessionMetaRef.current?.display_name ||
                    (sessionMetaRef.current?.email ? sessionMetaRef.current.email.split('@')[0] : '') ||
                    currentOrgName || 'O').charAt(0).toUpperCase()}
                </span>
                <div className="account-identity-text">
                  <span className="account-identity-name">
                    {sessionMetaRef.current?.display_name ||
                      (sessionMetaRef.current?.email ? sessionMetaRef.current.email.split('@')[0] : '') ||
                      currentOrgName || 'No organization'}
                  </span>
                  {sessionMetaRef.current?.email && (
                    <span className="account-identity-email">{sessionMetaRef.current.email}</span>
                  )}
                </div>
              </div>
              <button className="account-menu-profile" onClick={() => { goTab('profile', { profileSection: 'login' }); setAccountMenuOpen(false) }}>
                Profile
              </button>
              <button className="account-menu-profile" data-account-connected-agents="true" onClick={() => { goTab('profile', { profileSection: 'agents' }); setAccountMenuOpen(false) }}>
                Connected Agents
              </button>
              <div className="account-menu-micro-divider" />
              <button className="account-menu-logout" onClick={logout}>
                Log out
              </button>
              </div>

              <div className="account-menu-divider" />

              <div className="account-menu-section">
                <div className="account-menu-label">Organization</div>
                {/* #2494: org context row — static; tier badge lives here. */}
                <div className="account-menu-org">
                  <span className="account-avatar small" aria-hidden="true">
                    {(currentOrgName || 'O').charAt(0).toUpperCase()}
                  </span>
                  <span className="account-org-name">{currentOrgName || 'No organization'}</span>
                  {team?.tier && <span className="tier-badge">{TIER_LABELS[team.tier] || team.tier}</span>}
                </div>
                {teams.length > 1 && (
                  <>
                    <div className="account-menu-label">Switch organization</div>
                    {teams.map((t) => (
                      <button
                        key={t.org_id}
                        className={t.org_id === currentOrgId ? 'active' : ''}
                        aria-current={t.org_id === currentOrgId ? 'true' : undefined}
                        onClick={() => {
                          if (t.org_id !== currentOrgId) switchTeam(t.org_id)
                          setAccountMenuOpen(false)
                        }}
                      >
                        <span className="account-avatar small" aria-hidden="true">
                          {(t.org_name || 'T').charAt(0).toUpperCase()}
                        </span>
                        <span>{t.org_name}</span>
                        {t.org_id === currentOrgId && <span className="account-check" aria-hidden="true">✓</span>}
                      </button>
                    ))}
                  </>
                )}
                {/* #1875: invitee-side pending invites — OUTSIDE the
                    multi-team gate so single-team users also see invites. */}
                {pendingInvites && pendingInvites.length > 0 && (
                  pendingInvites[0] && pendingInvites[0]._loadError ? (
                    <div className="account-invite" role="alert">
                      <span className="dim small">{pendingInvites[0]._loadError}</span>
                    </div>
                  ) : (
                  <>
                    <div className="account-menu-label">Invites</div>
                    {pendingInvites.map((inv) => (
                      <div key={inv.invitation_id} className="account-invite">
                        <div className="account-invite-text">
                          <span className="account-invite-team">{inv.org_name}</span>
                          <span className="dim small">{inv.inviter_email ? `by ${inv.inviter_email}` : ''}</span>
                          {inv.error && <span className="account-invite-error" role="alert">{inv.error}</span>}
                        </div>
                        <div className="account-invite-actions">
                          <button
                            className="ghost small"
                            disabled={pendingInvitesBusy !== ''}
                            aria-busy={pendingInvitesBusy === inv.invitation_id}
                            onClick={() => acceptPendingInvite(inv)}
                          >
                            {pendingInvitesBusy === inv.invitation_id && <InlineSpinner />}
                            {pendingInvitesBusy === inv.invitation_id ? 'Joining…' : 'Accept'}
                          </button>
                          <button
                            className="ghost small"
                            disabled={pendingInvitesBusy !== ''}
                            onClick={() => declinePendingInvite(inv)}
                          >
                            Decline
                          </button>
                        </div>
                      </div>
                    ))}
                    </>
                ))}
                <button className="account-menu-create" onClick={openCreateTeamDialog}>
                  + Create new organization
                </button>
              </div>
            </div>
          )}
        </div>
        </div>
        {/* #1877: create-team dialog. #2789: three modes — the ordinary name
            dialog (under the cap), the one-free-org three-option gate, and the
            paid-new-org purchase flow (name + plan → Checkout). The gate is
            server-driven: the structured 402 code selects the mode, and the
            account-menu pre-check opens it directly at the cap. */}
        {createTeamOpen && (
          <div className="modal-backdrop" onClick={() => { if (!createTeamBusy) closeCreateTeam() }}>
            {/* #2789: the dialog's accessible name is the CURRENT mode's
                heading, so limit mode announces the gate copy (not a generic
                "Create a new organization"): `create-org-title-*` ids are the
                mode headings (name mode has no desc), `create-org-desc-*` are
                the explanation paragraphs. */}
            <div className="modal" role="dialog" aria-modal="true"
                 aria-labelledby={createTeamMode === 'limit' ? 'create-org-title-limit'
                   : createTeamMode === 'purchase' ? 'create-org-title-purchase'
                   : 'create-org-title-name'}
                 aria-describedby={createTeamMode === 'limit' ? 'create-org-desc-limit'
                   : createTeamMode === 'purchase' ? 'create-org-desc-purchase'
                   : undefined}
                 ref={createTeamDialogRef}
                 tabIndex={-1}
                 onClick={(e) => e.stopPropagation()}
                 onKeyDown={(e) => {
                   // #2577: APG modal containment — wrap Tab/Shift+Tab at the
                   // dialog boundary. Background is inert too
                   // (applyBackgroundInert), so this keeps focus inside even
                   // when the browser would otherwise hand it to the url bar.
                   if (e.key === 'Tab') { if (containTabFocus(e.currentTarget, { shiftKey: e.shiftKey })) e.preventDefault() }
                   else if (e.key === 'Escape' && !createTeamBusy) closeCreateTeam()
                 }}>
              {createTeamMode === 'limit' ? (
                <>
                  {/* #2789 (code-review): each mode's heading is the dialog's
                      accessible NAME (aria-labelledby) — a screen reader must
                      hear the gate, not a generic "Create a new organization". */}
                  <h3 id="create-org-title-limit">You can only have one free organization</h3>
                  <p className="dim" id="create-org-desc-limit">{withLimitContact("Individual users can create one organization. To create another, purchase a subscription for it — or upgrade your current organization.")}</p>
                  {createTeamError && <p className="error" role="alert">{createTeamError}</p>}
                  <div className="row" style={{ marginTop: 12 }}>
                    {/* #2392 (a11y): autoFocus moves focus INTO the dialog on
                        open in every mode (the name/purchase inputs autofocus
                        in theirs). */}
                    <button className="btn-primary" autoFocus onClick={() => { setCreateTeamError(''); setCreateTeamMode('purchase') }}>
                      Purchase subscription for a new organization
                    </button>
                    <button className="ghost" onClick={upgradeCurrentOrg}>
                      Upgrade current organization
                    </button>
                    <button className="ghost" onClick={closeCreateTeam}>Cancel</button>
                  </div>
                </>
              ) : createTeamMode === 'purchase' ? (
                <>
                  <h3 id="create-org-title-purchase">Purchase a subscription for a new organization</h3>
                  <p className="dim" id="create-org-desc-purchase">The organization is created once your payment completes — an abandoned checkout leaves nothing behind.</p>
                  <input
                    aria-label="Organization name"
                    placeholder="Organization name"
                    autoFocus
                    value={createOrgName}
                    onChange={(e) => setCreateOrgName(e.target.value)}
                    onKeyDown={(e) => { if (e.key === 'Enter' && !createTeamBusy) startNewOrgCheckout() }}
                  />
                  <div className="row" style={{ marginTop: 8 }} role="group" aria-label="Plan">
                    {newOrgPlanOptions(team).map((p) => (
                        <button
                          key={p.tier}
                          type="button"
                          className={createTeamPlan === team.checkout_price_ids[p.tier] ? 'btn-primary small' : 'ghost small'}
                          aria-pressed={createTeamPlan === team.checkout_price_ids[p.tier]}
                          onClick={() => setCreateTeamPlan(team.checkout_price_ids[p.tier])}
                        >
                          {p.label} · ${p.price}/mo
                        </button>
                      ))}
                  </div>
                  {/* #4815: metered-tier disclosure for the SELECTED plan, from
                      the same pricing.json source the Billing grid reads. */}
                  {newOrgSelectedPlan?.overageLine && (
                    <p className="dim small" style={{ marginTop: 6 }}>{newOrgSelectedPlan.overageLine}</p>
                  )}
                  {createTeamError && <p className="error" role="alert">{createTeamError}</p>}
                  <div className="row" style={{ marginTop: 12 }}>
                    <button className="btn-primary" onClick={startNewOrgCheckout} disabled={createTeamBusy}>
                      {createTeamBusy ? 'Opening checkout…' : 'Continue to checkout'}
                    </button>
                    <button className="ghost" onClick={() => { setCreateTeamError(''); setCreateTeamMode('limit') }} disabled={createTeamBusy}>
                      Back
                    </button>
                  </div>
                </>
              ) : (
                <>
                  <h3 id="create-org-title-name">Create a new organization</h3>
                  <input
                    aria-label="Organization name"
                    placeholder="Organization name"
                    autoFocus
                    value={createOrgName}
                    onChange={(e) => setCreateOrgName(e.target.value)}
                    onKeyDown={(e) => { if (e.key === 'Enter' && !createTeamBusy) handleCreateTeam() }}
                  />
                  {createTeamError && <p className="error" role="alert">{createTeamError}</p>}
                  <div className="row" style={{ marginTop: 12 }}>
                    <button className="btn-primary" onClick={handleCreateTeam} disabled={createTeamBusy}>
                      {createTeamBusy ? 'Creating…' : 'Create organization'}
                    </button>
                    <button className="ghost" onClick={closeCreateTeam} disabled={createTeamBusy}>Cancel</button>
                  </div>
                </>
              )}
            </div>
          </div>
        )}
        {/* #4639: the header tier badge never SELLS to a paid tier. Free/anon
            still get an upgrade path — a real checkout control, never the
            marketing pricing page (a link there is a dead end, and it was the
            upsell the owner hit on Solo). A paid tier shows its name only.
            The redundant header plan-management button (#1290) is REMOVED —
            the Billing tab owns that.
            #4773: the control's tier and its price id come from ONE
            resolution (`headerUpgradeCta`) — the advertised tier's own id in
            the server's per-tier map — so the label can never name a tier
            other than the one checkout will be opened for. The tier is named
            in the label for exactly that reason, and a deployment that does
            not sell it (a partial catalog, #2789) shows the plain badge
            rather than a dead control. */}
        {team && headerUpgradeEligible(team) && headerUpgrade.priceId ? (
          <button className="tier-badge" onClick={() => upgradeToPrice(headerUpgrade.priceId)} disabled={checkoutPending}>
            {checkoutPending ? 'Opening checkout…' : `Upgrade to ${TIER_LABELS[headerUpgrade.tier] || headerUpgrade.tier}`}
          </button>
        ) : team ? (
          <span className={`tier-badge${team.tier === 'team' ? ' tier-team' : ''}`}>
            {(TIER_LABELS[team.tier] || team.tier || 'free')} tier
          </span>
        ) : null}
        {/* #14686: the badge's title names the surface that actually exists — the
            alerts live in the header's notifications menu now, and "security
            alerts" was the heading of the block this issue removed.

            TWO decisions meet on this line and BOTH survive:
              * #14687/#14702 (calibration) retired "Suspicious activity detected"
                — a `flag` row is a rate MEASUREMENT, and accusing a customer of
                suspicious activity for one is the false-incident framing that
                lane removed. Its verb is "measured", not "detected".
              * #14686 retires the old pointer to the heading of the block this PR
                deletes. A pointer to a surface that no longer exists is how a
                reader learns the dashboard is stale.
            So: main's verb, this PR's destination. Neither half is optional —
            reverting either one re-introduces a defect the other fixed.
            ⛔ Do not spell the RETIRED pointer out in this file: the pin in
            `securityAlerts.test.js` asserts its absence from this source, so a
            comment that quotes it fails the very test it is explaining. */}
        {team && team.status === 'flagged' && (
          <span className="tier-badge" title="Unusual activity measured — see notifications">⚠ flagged</span>
        )}
      </header>

      <main>
        {/* #1841: screen-reader progress cue for the overview skeleton —
            role=status is implicitly aria-live=polite, so the transition
            (Loading overview… → Overview loaded) is announced without the
            shimmering frames (which are aria-hidden).
            #1842 P2-3: the text keys on overviewAnnounced state (flipped
            when the overview data actually completes), never on `team` alone
            (announced while per-card shimmers still ran) and never on the
            tab (a text change on tab-switch re-announced). Once flipped the
            text is stable, so the live region speaks exactly once. */}
        <p className="sr-only" role="status">
          {tabStatusText}
        </p>
        {suspended && (
          <div className="error banner" role="alert">
            ⚠️ {suspended.message || 'This organization has been suspended due to unusual activity.'}
            {suspended.appeal_url && (
              <span>
                {' '}— <a href={suspended.appeal_url} target="_blank" rel="noreferrer">Appeal suspension</a>
              </span>
            )}
          </div>
        )}
        {/* #8249: the rotate refusal renders from the ACTIVE team's retained
            outcome record, not from the `error` slot. The slot is not
            team-keyed and `loadAll` owns it (it overwrites the value from its
            own catch), so a switch landing on the rotate RTT used to drop the
            one message that tells the user their key was destroyed; the same
            element, the same treatment, but a source that outlives the switch
            and is scoped to the team whose row the message names. The retained
            refusal also OUTRANKS a live `error`: the plaintext-less path's own
            follow-up `loadAll('')` writes into that slot, so a compound
            failure must not replace the destroyed-key message (see
            `errorBannerText`). */}
        {(error || rotateRefusalText || rotateAmbiguousText) && (
          <div className="error banner">
            {errorBannerText(error, rotateRefusalText, rotateAmbiguousText)}
            {/* #4639: a genuine limit refusal offers the route that WORKS for
                this team — checkout for a free/anon buyer, the portal for an
                existing Stripe customer (checkout 409s on an active
                subscription). No route → no nudge, never a dead control. */}
            {shouldNudgeUpgrade(error) && limitNudgeRoute === 'checkout' && (
              <span>
                {' '}— <button className="ghost" onClick={upgrade} disabled={checkoutPending}>
                  {checkoutPending ? 'Opening checkout…' : 'Upgrade plan'}
                </button>
              </span>
            )}
            {shouldNudgeUpgrade(error) && limitNudgeRoute === 'portal' && (
              <span>
                {' '}— <button className="ghost" onClick={manageBilling} disabled={billingPending}>
                  {billingPending ? 'Opening portal…' : 'Manage subscription'}
                </button>
              </span>
            )}
          </div>
        )}

        {/* #14686: NOTHING renders here any more. The alert feed is CHROME —
            `NotificationBell` in the header — because a block inside <main> that
            pushes the overview content down and cannot be put away is the defect
            the owner reported, not the layout. */}
        {tab === 'overview' && team === null && (
          // #1841: frames-first — the overview grid renders IMMEDIATELY as
          // skeleton frames (the old code gated the WHOLE section on /v1/team,
          // leaving the tab empty below the menu until the round-trip
          // resolved, then popping all six cards at once). aria-busy tells
          // assistive tech content is on the way; the role=status cue above
          // announces the transition. The reentry / empty-state / graph-
          // missing branches below take over unchanged once the team lands.
          // #1842 P2-5: a FAILED team switch (restore error) leaves team null
          // forever — render the real card frame with '—' values so it reads
          // as a load failure, not an eternal shimmer.
          // #1842 P1 (re-review, b): frameStale — the same '—' frame after
          // the 15s skeleton floor, covering the no-error eternal shimmer
          // (loadTeams no-op / loader never ran).
          // #2000 (W4): the skeleton mirrors the CALM Overview's EXACTLY-3
          // element shape (DE2E-2: connection status / memory digest / next
          // action) — never the old 6 stat-card frame.
          <section className="overview" aria-busy={!error && !frameStale}>
            <h2>Overview</h2>
            <div className="cards">
              {error || frameStale
                ? ['Connection status', 'Memory digest', 'Next action'].map((label) => (
                    <div className="card" key={label}>
                      <div className="card-val">—</div>
                      <div className="card-label">{label}</div>
                    </div>
                  ))
                : ['Connection status', 'Memory digest', 'Next action'].map((label) => (
                    <div className="card" key={label}>
                      <div className="card-val"><span className="skeleton" style={SKEL_VALUE} aria-hidden="true" /></div>
                      <div className="card-label"><span className="skeleton" style={SKEL_LABEL} aria-hidden="true" /></div>
                    </div>
                  ))}
            </div>
          </section>
        )}
        {tab === 'overview' && team && showReentryCard && (
          // #1643/#1692: re-entry — a returning user with an empty graph gets
          // the getting-started wizard (harness → integrations → skills →
          // seed), not a raw-curl dead end.
          <section className="overview empty-state graph-missing">
            <h2>Continue setting up {shownOrgName || 'your organization'}</h2>
            {/* #2361 review-r3: the card's key copy resolves from durable
                ROWS + role (never the in-memory snippet, which is dropped at
                wizard end): members can't create keys, and a fresh owner
                create would 402 once the org's key allowance is used. */}
            <p className="dim">
              {/* #4637: the OWNER arm's key state and the fork both come from
                  `ownerCardProps` (note module) — one derivation, executed by
                  the note module's render tests. The member arm keeps its own
                  key-state branch to SELECT copy: its two lead-ins assert
                  nothing about which key is usable (its live arm says "You're
                  in"), so it never needs the owner's derivation. */}
              {isOwnerAdmin
                ? <OwnerEmptyStateKeyNote {...ownerCardProps({ variant: 'reentry', isBuildFork, connectGate })} />
                : (snippetKey || connectGate.mode === 'existing'
                    ? <>{isBuildFork
                        ? REENTRY_BUILD_LEAD_IN
                        : REENTRY_KEYED_LEAD_IN}<MemberEmptyStateKeyNote variant="reentry" buildFork={isBuildFork} /></>
                    : <>{isBuildFork
                        ? REENTRY_BUILD_LEAD_IN
                        : REENTRY_SELF_LEAD_IN}<MemberEmptyStateKeyNote variant="reentry" buildFork={isBuildFork} /></>)}
            </p>
            <div className="empty-actions">
              {/* #2005 (W9): door — the empty-state CTA drives the same state
                  machine as every other entry point (openResumeWizard). */}
              <button className="btn-primary" onClick={openResumeWizard}>
                Continue setup →
              </button>
              {keyTabAffordance({ snippetKey, connectGate, isOwnerAdmin }) && (
                // #4637: the gate, not `snippetKey`, decides this affordance too
                // — `keyTabAffordance` (note module) is the one derivation, and
                // its verdict is executed by the note module's tests. The owner
                // MINT clause names the API Keys tab, and the button must be
                // there whenever the gate says no key is live, including the
                // stale reveal case (`snippetKey` truthy, gate says 'mint'),
                // where the old `!snippetKey` gate withheld it in the same
                // render that told the owner to go there. The `!snippetKey` half is kept so the
                // pre-existing affordance for a key-less organization is
                // unchanged.
                // #4628: the tab is an OWNER/ADMIN surface (POST /v1/team/keys
                // is `_require_owner_admin`) and only the owner arms' copy
                // names it — the member arms route to the setup step instead
                // (`MemberEmptyStateKeyNote`). So the role is a conjunct: a
                // member is never handed a control whose destination refuses
                // them. The card's primary — `Continue setup →` above — is
                // every role's working destination.
                <button type="button" className="ghost" onClick={() => setTab('keys')}>
                  Go to API Keys →
                </button>
              )}
            </div>
          </section>
        )}
        {tab === 'overview' && team && !showReentryCard && overviewGraphMissing && (
          // #1591 (UX design): a clear first-data card — plain copy, a
          // styled copyable snippet, and a single primary action.
          <section className="overview empty-state graph-missing">
            <h2>Continue setting up {shownOrgName || 'your organization'}</h2>
            {connectGate.key ? (
              // #1831 P2-1: only show the copyable snippet when a real key
              // exists — after a recoverable mint failure (#1830) the state
              // is '' and the snippet would render `Bearer ` with an empty
              // key (and the "key is live" copy would be false). #2246: the
              // key source is snippetKey (welcomeKey || apiKey) — the
              // first-timer's in-memory reveal, never a localStorage read.
              // #4637: the condition is the GATE's own held plaintext,
              // `connectGate.key` — ONE fact, not the conjunction of two. It is
              // exactly the key `firstDataSnippet` prints: `connectKeyGate`
              // returns the validated `welcomeKey` here and nothing in any other
              // mode, so `snippetKey` (welcomeKey || apiKey) equals it whenever
              // this branch renders. Keying the branch on `snippetKey` alone
              // printed "Your Organization and API key are live" over a reveal
              // whose row was revoked/rotated, and even `snippetKey &&
              // keyIsLive` let that through whenever the Organization happened
              // to hold a DIFFERENT usable row (mode 'existing'): the gate then
              // holds no plaintext at all, so any truthy `snippetKey` is stale.
              // If the gate holds no plaintext the card renders the note below,
              // which takes its own live/no-key arm from the same gate mode.
              // The reveal path itself: `welcomeKey` truthy ⇒ the gate resolves
              // 'embed' while the rows are unloaded, so the snippet is not
              // flickered away while the keys GET is in flight.
              <>
                <p className="dim">
                  {/* #4637: the call to action names the connect route too, so it
                      is fork-derived from the same shared source as the arms
                      above (the build fork sets up the SDK and has no chooser). */}
                  Your Organization and API key are live — the graph is created the moment
                  you add data. {graphMissingCta(isBuildFork)}
                </p>
                <div className="snippet-wrap">
                  <pre className="snippet">{firstDataSnippet}</pre>
                  <button
                    type="button"
                    className="snippet-copy"
                    onClick={(e) => copyInline(e, firstDataSnippet, 'Copy')}
                  >
                    Copy
                  </button>
                </div>
              </>
            ) : (
              // #2361 review-r2: role-aware — a member can't create keys and
              // a second fresh create would 402 once the 2-key allowance is
              // used. Members get the ask-owner path; the keys tab is still
              // one click away for owners (their only first-party surface).
              // ⚠️ The gate-mode clause below is NOT cap-aware (#4637): the
              // allowance check (`capNotice`/`wizardDurableCapped`) is the
              // wizard affordance's, not this card's — the same blind spot the
              // pre-change string had. See OWNER_NO_KEY_AT_STEP in the note
              // module.
              // #4637: the owner's key state comes from `ownerCardProps` (note
              // module) — the same gate-derived fact the re-entry arm uses, not
              // this card's `snippetKey` branch.
              <p className="dim">
                {isOwnerAdmin
                  ? <OwnerEmptyStateKeyNote {...ownerCardProps({ variant: 'graph-missing', isBuildFork, connectGate })} />
                  : <>{isBuildFork
                      ? GRAPH_MISSING_BUILD_LEAD_IN
                      : GRAPH_MISSING_SELF_LEAD_IN}<MemberEmptyStateKeyNote variant="graph-missing" buildFork={isBuildFork} /></>}
              </p>
            )}
            <div className="empty-actions">
              {/* #4637: the second action names a ROUTE — the agent-connection
                  route, whose destination for the self fork is the onboarding
                  funnel URL (overviewEmptyAction.js documents that it is not a
                  chooser for a signed-in user; that dead end is #3890's). The
                  BUILD fork renders no such route at all. The action set is a
                  component (overviewEmptyAction.js), derived from the same
                  `isBuildFork` the notes consume, so a build-fork organization
                  is offered the SDK route its own step 2 offers.
                  #4628: the PRIMARY action is role-derived. `Go to API Keys →`
                  is owner/admin-only (POST /v1/team/keys is
                  `_require_owner_admin`, and the tab's copy tells a key-less
                  member to "paste an existing key into the setup step") — a
                  member has no key to paste and cannot create one, so sending
                  them there was a dead end. A member's primary opens THAT step
                  (`openResumeWizard`, the #2005 resume door, which
                  `resumeStep` resolves to CONNECT for this card's state —
                  `overviewGraphMissing` — rather than DONE) and the previous
                  API Keys button is not rendered at all. */}
              <GraphMissingEmptyStateActions
                buildFork={isBuildFork}
                isOwnerAdmin={isOwnerAdmin}
                onGoToKeys={() => setTab('keys')}
                onContinueSetup={openResumeWizard}
              />
            </div>
          </section>
        )}
        {tab === 'overview' && team && !showReentryCard && team.graph_ready !== false && (team.point_count ?? 0) === 0 && (
          // #3832 (D5): connected-and-genuinely-empty. The copy is the owner's
          // APPROVED string, built verbatim from `d5-copy-v2.md` (③) — do not
          // reword. #3890: the approved [Integrations] action is now SHIPPED as
          // the state's ONE primary action — a real link to the live home of
          // the four source toggles, Settings → Memory sources (where the
          // agent-session recorder actually lives). The wizard has NO
          // integrations step, so the old external 'welcome' destination was a
          // dead end. [Tortoise Decide] still has no in-product destination (it
          // is an agent/CLI skill) and so still ships no button — never a dead
          // or disabled one. The CLI command stays as the demoted secondary.
          <section className="overview empty-state">
            <h2>No memories yet</h2>
            <p className="dim">
              Your memory is connected — there's nothing in it yet. There are two ways to add
              memory: <strong>Integrations</strong> (that's where the agent-session recorder
              lives), or <strong>Tortoise Decide</strong>.
            </p>
            <div className="empty-actions">
              <OverviewEmptyActions snippetKey={snippetKey} />
            </div>
          </section>
        )}
        {tab === 'overview' && team && !showReentryCard && team.graph_ready !== false && (team.point_count ?? 0) > 0 && (
          // #2000 (W4): the CALM Overview — EXACTLY 3 elements (DE2E-2):
          // connection status + memory digest + next action. ZERO feature
          // toggles — every source toggle (github_connected, github_indexed,
          // github_docs_indexed, session_recording) lives in Settings →
          // Memory sources; the Setup-guide card lives in Settings → Setup
          // guide (this grid renders the same state as its next-action
          // element). Stat cards relocated to their tabs (Billing shows
          // usage/points/graphs/users; Graphs/Members/API-Keys tabs show
          // their own lists; Backups moved to the API Keys tab).
          <section className="overview" aria-label="Overview">
            <h2>Overview</h2>
            <div className="cards">
              <OverviewConnectionCard state={onboarding} loading={onboardingLoading} />
              <OverviewDigestCard points={team.point_count ?? 0} />
              <OverviewNextActionCard state={onboarding} loading={onboardingLoading} onOpenSettings={() => goTab('settings', { settingsSection: 'general' })} />
            </div>
            <div className="overview-actions" style={{ marginTop: 12 }}>
              <button type="button" className="ghost small" onClick={() => goTab('map', { mapRoute: { kind: 'index', id: null } })}>
                Open Goal &amp; Decision Map →
              </button>
            </div>
          </section>
        )}

        {tab === 'settings' && team && (
          <SettingsTab
            key={currentOrgId || 'no-org'}
            section={settingsSection}
            onSelectSection={(nextSec) => goTab('settings', { settingsSection: nextSec })}
            state={currentOrgOnboarding}
            loading={onboardingLoading}
            onResumeSetup={openResumeWizard}
            github={wizardGithub}
            githubConnected={!!(currentOrgOnboarding && currentOrgOnboarding.github_connected)}
            reposCount={reposLoaded && !reposLoadFailed ? reposList.length : null}
            onConnectGithub={wizardConnectGithub}
            githubError={memoryErrors.issues}
            githubDisconnect={githubDisconnect}
            onOpenGithubDisconnect={openGithubDisconnect}
            onCloseGithubDisconnect={closeGithubDisconnect}
            onConfirmGithubDisconnect={disconnectGithub}
            githubDisconnectDialogRef={githubDisconnectDialogRef}
            sessions={sessions}
            sessionsOn={currentOrgOnboarding ? Boolean(currentOrgOnboarding.session_recording) : null}
            sessionsLoaded={sessionsLoaded}
            memorySourcesProps={memorySourcesProps}
            graphs={graphs}
            orgId={currentOrgId}
            team={team}
            currentOrgName={currentOrgName}
            isOwner={isOwner}
            billingContent={billingContent}
            dashboardKeyLoginNode={dashboardKeyLoginNode}
            onOpenKnowledgeSources={() => goTab('map', { knowledgeSources: true })}
            onOpenAccessActivity={advancedPermissions && isOwnerAdmin ? () => goTab('access', { accessSubTab: 'activity' }) : null}
            onOpenConnectedAgents={() => goTab('profile', { profileSection: 'agents' })}
            onOpenExportOrg={() => openExportDialog(null)}
            requestedGithubSeq={settingsGithubSeq}
            onGithubPanelRendered={handleGithubPanelRendered}
            onConsumeGithubSeq={handleConsumeGithubSeq}
            hostedConnectors={isOwnerAdmin ? {
              api,
              orgId: permissionsOrgId,
              surface: 'settings',
              deferModal: Boolean(
                reauthDialogVisible || exportDialogVisible || revealKeyVisible
                || keyModalOpen || packsGraphId || createTeamOpen
                || githubDisconnectArmed || deleteAccountArmed,
              ),
              initialOpenSource: hostedConnectorReturn?.sourceType || null,
              initialReturnStatus: hostedConnectorReturn?.status || null,
              initialReturnReason: hostedConnectorReturn?.reason || null,
              initialOAuthPayload: hostedConnectorReturn?.status === 'oauth_callback' ? { code: hostedConnectorReturn.code, state: hostedConnectorReturn.state } : null,
              onClearReturn: clearHostedConnectorReturn,
            } : null}
            packs={{
              graphId: packsHomeGraphId,
              status: packsHomeStatus === 'idle' ? 'loading' : packsHomeStatus,
              body: packsHomeBody,
              error: packsHomeError,
              canManage: isOwnerAdmin,
              graphsStatus,
              onRetryGraphs: () => loadGraphs(currentOrgId),
              onSelectGraph: (gid) => {
                setPacksHomeGraphId(gid)
                setPacksHomeBody(null)
                setPacksHomeStatus('loading')
              },
              onOpen: (trigger) => loadGraphPacks(packsHomeGraphId, trigger),
              onReload: () => loadPacksSummary(packsHomeGraphId),
            }}
          />
        )}

        {tab === 'profile' && (
          <ProfileTab
            inv={identityInv}
            loading={identityLoading}
            error={identityError}
            onRetry={fetchIdentity}
            onUnlink={handleUnlink}
            unlinkBusy={profileBusy === 'unlink'}
            onAddOAuth={handleAddOAuth}
            onAddEmail={handleAddEmail}
            addBusy={profileBusy === 'oauth' || profileBusy === 'email' || profileBusy === 'reauth'}
            addError={profileError}
            onResend={handleResend}
            resendBusy={profileBusy === 'resend'}
            connectedAgentsProps={authMode === 'session' ? {
              api,
              currentOrgId: currentOrgId || '',
              teams,
              currentOrgGraphs: graphs,
              currentOrgSpaces: (permData.config?.enabled && permData.config?.mode === 'enforce' && Array.isArray(permData.config?.spaces))
                ? permData.config.spaces.filter((s) => s && s.preset !== 'restricted_exec_hr_finance')
                : [],
              session: connectedAgentsSession,
            } : null}
          />
        )}
        {/* #4029: personal-account deletion lives on the Profile tab and only
            for a real SESSION account — a key-login has no auth account to
            delete (the server answers `unsupported` in registry mode). */}
        {/* #4029/#8670: the card renders from the GATE (`deleteAccountGate`) —
            the tab/auth/identity chain only, never the open-bit. It is also one
            condition WIDER than `deleteAccountArmed`, the flag the inert effect
            is keyed on, so a flip of ANY gate condition — the tab, the auth
            mode, or an identity read landing null — clears the flag too and the
            effect cleans up instead of stranding `inert` on the page with no
            dialog left to release it. Rendering from the flag itself would be a
            closed circle: this component owns both the `Delete account` opener
            and the dialog, so its only opener could never mount before it was
            already open (#9170 review P1). */}
        {deleteAccountGate && (
          <DeleteAccountSection
            open={deleteAccountOpen}
            busy={deleteAccountBusy}
            error={deleteAccountError}
            result={deleteAccountResult}
            onOpen={() => {
              rememberFocusedTrigger(deleteAccountRestoreRef)
              setDeleteAccountError('')
              setDeleteAccountResult(null)
              setDeleteAccountOpen(true)
            }}
            onCancel={() => {
              // Every non-logout close path (Cancel, backdrop, Escape): close,
              // drop the response state, and hand focus back to the opener.
              setDeleteAccountOpen(false)
              setDeleteAccountResult(null)
              // #8670: release the inert background BEFORE the restore — an inert
              // element is not focusable, so the restore would no-op (#2577).
              if (deleteAccountInertRef.current) deleteAccountInertRef.current()
              const restored = restoreFocus(deleteAccountRestoreRef)
              if (!restored && typeof document !== 'undefined') {
                const opener = document.querySelector('section[aria-labelledby="delete-account-heading"] > button')
                if (opener && typeof opener.focus === 'function') opener.focus()
              }
            }}
            onConfirm={deleteAccount}
            onDone={finishAccountDeletion}
            dialogRef={deleteAccountDialogRef}
          />
        )}
        {tab === 'access' && (
          <div className="access-shell" role="region" aria-label="Graphs and Access">
            <div className="access-subnav" role="tablist" aria-label="Graphs and Access sections" aria-orientation="horizontal">
              {accessSubTabs.map((st, idx) => {
                const active = effectiveAccessSubTab === st.id
                const qCount = st.id === 'activity' ? (permData.pendingQuarantineCount || 0) : 0
                return (
                  <button
                    key={st.id}
                    type="button"
                    role="tab"
                    aria-selected={active}
                    tabIndex={active ? 0 : -1}
                    data-access-subtab={st.id}
                    className={`access-subtab-btn${active ? ' active' : ''}`}
                    onClick={() => goTab('access', { accessSubTab: st.id })}
                    onKeyDown={(e) => handleTablistKeyDown(e, accessSubTabs, idx, (next) => goTab('access', { accessSubTab: next.id }))}
                  >
                    {st.label}
                    {qCount > 0 && <span className="badge access-quarantine-badge">{qCount}</span>}
                  </button>
                )
              })}
            </div>

        {effectiveAccessSubTab === 'agents' && (
          <section>
            <div className="row">
              <div>
                <h2>Agents &amp; Keys</h2>
                <p className="dim small" style={{ marginTop: 2 }}>
                  Manage Organization API keys and agents. For personal OAuth agents you authorized, open{' '}
                  <button type="button" className="ghost small" onClick={() => goTab('profile', { profileSection: 'agents' })}>
                    Profile → Connected Agents
                  </button>.
                </p>
              </div>
              {isOwnerAdmin && (
                <button className="ghost" onClick={() => openNewKeyModal()}>+ New key</button>
              )}
            </div>
            {/* #3874: the allowance stated BEFORE the cap — the same
                server field the create/rotate 402s derive their number from
                (keyAllowance.js), rendered from the RAW keys payload so the
                count matches the mint gate's predicate. Gated on keysLoaded:
                the `keys` state starts [] and fills asynchronously, so
                without the gate the line would read "0 in use" before the
                read lands (a fabricated count). Nothing renders when the
                server has not supplied a limit (never fabricate one). */}
            {keysLoaded && allowanceLine(team, keys) && (
              <p className="dim small" style={{ margin: '0 0 1rem' }} data-key-allowance>
                {allowanceLine(team, keys)}
              </p>
            )}
            {!isOwnerAdmin && (
              <p className="dim small" style={{ margin: '0 0 1rem' }}>
                Only owners and admins can create or rotate keys in this dashboard. Paste an existing key into the setup step to connect an agent.
              </p>
            )}
            {/* #1148-ux review: "Lost your key? Generate a new one" removed — the + New key button already covers it. */}
            {/* #4330: the SAME notice component the create-key modal renders. */}
            {capNotice && <CapNotice text={capNotice} team={team} route={nudgeRoute(team)} checkoutPending={checkoutPending} billingPending={billingPending} onUpgrade={upgradeToPrice} onManage={manageBilling} />}

            {/* #4355/#4429: the rotate partial-state disclosure, read from the
                ACTIVE team's retained rotate outcome. `replaced_revoked:false`
                means the replacement was created but the displaced row could
                not be revoked AND its rollback failed — BOTH keys are live, so
                the count is one over what the user intended and the table
                lists a key they meant to retire. Rendered as its own
                persistent notice (not the transient `error` slot, which
                `loadAll` overwrites). The team scope is the outcome record's:
                a switch retains the outcome but never renders it here. */}
            {rotateNoticeText && (
              <p className="small" role="alert" data-rotate-notice
                 style={{ margin: '0 0 1rem', color: 'var(--warn, #b45309)' }}>
                {rotateNoticeText}
              </p>
            )}

            {/* #2735: rotate's replacement reveal. #2667 moved create-key
                into the Create API key modal and DELETED the standalone
                `.new-key` block — but regenerateKey still set newKey/
                newKeyExpiresAt, so a rotate minted the replacement and then
                never showed it (the user could not configure the new key).
                Restored inline from its OWN outcome state (`rotateOutcomes`),
                so the create modal's dismiss paths (which clear newKey) can
                never destroy this already-revoked-old-key replacement, and a
                team switch can no longer destroy it either (#4429). */}
            {rotatedKeyReveal && (
              <div className="new-key">
                <strong>Your new key (shown once):</strong>
                <code className="key-value">{rotatedKeyReveal}</code>
                {rotateOutcome.expiresAt ? (
                  <span className="dim">expires {fmtExpiryDate(rotateOutcome.expiresAt)}</span>
                ) : (
                  <span className="dim">never expires</span>
                )}
                {/* #4342: the copy rides `copyRotatedKey`, whose plaintext read
                    is type-guarded the same way as the gate above — the raw
                    state is never handed to the clipboard. */}
                <button className="ghost small" onClick={copyRotatedKey}>Copy &amp; done</button>
              </div>
            )}
            {/* #2246 (ADR-010): the keys table is uniform — every durable row
                carries the same owner action set (rename / toggle / trash /
                Rotate); no "in use by this dashboard" row, no rotate-only
                suppression (the browser never holds a key, so no row is held).
                .keys-table-wrap = overflow-x:auto for the 4-action cell on
                320-375px viewports. */}
            {revokedManagedKeys.length > 0 && (
              <div className="keys-revoked-toggle">
                <button
                  type="button"
                  className="ghost small"
                  aria-expanded={showRevokedKeys}
                  onClick={() => setShowRevokedKeys((v) => !v)}
                >
                  {showRevokedKeys ? 'Hide revoked' : `Show revoked (${revokedManagedKeys.length})`}
                </button>
              </div>
            )}
            <div className="keys-table-wrap">
            <table>
              <thead><tr><th scope="col">Name</th><th scope="col">Prefix</th><th scope="col">Created</th><th scope="col">Last used</th><th scope="col">Expires</th><th scope="col">Status</th><th scope="col">Access</th><th scope="col">Graph</th><th scope="col"><span className="sr-only">Actions</span></th></tr></thead>
              <tbody>
                {visibleManagedKeys.length === 0 && (
                  <tr><td colSpan="9" className="dim">{managedKeys.length === 0 ? 'No keys yet.' : 'No active keys.'}</td></tr>
                )}
                {visibleManagedKeys.map((k) => {
                  const keyStatus = apiKeyStatus(k)
                  const accessLabel = keyAccessLabel(k)
                  const graphLabel = keyGraphLabel(k, graphs)
                  const perms = keyPermissions(k, graphs)
                  return (
                  <tr key={k.id}>
                    <td>
                      {editingKeyId === k.id ? (
                        <input
                          autoFocus
                          maxLength={64}
                          className="key-name-input"
                          value={editingKeyName}
                          placeholder="Label"
                          aria-label={`Label for key ${k.key_prefix || k.id?.slice(0, 8)}`}
                          onChange={(e) => setEditingKeyName(e.target.value)}
                          onKeyDown={(e) => {
                            if (e.key === 'Enter') { e.preventDefault(); e.target.blur() }
                            if (e.key === 'Escape') { renameCancelRef.current = true; setEditingKeyId(null); e.target.blur() }
                          }}
                          onBlur={() => {
                            if (renameCancelRef.current) { renameCancelRef.current = false; return }
                            renameKey(k.id, editingKeyName)
                          }}
                        />
                      ) : (
                        <span className="key-name">
                          {keyDisplayName(k) ? keyDisplayName(k) : <span className="dim">—</span>}
                          {!k.revoked_at && isOwnerAdmin && (
                            <button
                              className="ghost small key-rename"
                              onClick={() => { renameCancelRef.current = false; setEditingKeyId(k.id); setEditingKeyName(k.name || '') }}
                              aria-label={`Rename key ${k.key_prefix || k.id?.slice(0, 8)}`}
                              title="Rename key"
                            ><PencilIcon /></button>
                          )}
                        </span>
                      )}
                    </td>
                    <td><code>{k.key_prefix || k.id?.slice(0, 12)}</code></td>
                    <td>{fmtTime(k.created_at || k.createdAt)}</td>
                    {/* #2476: Last used cell — relative time + an absolute-date
                        title tooltip when the row has a last_used_at (#685 writes
                        it through on use; list_api_keys serializes null for
                        never-used keys). 'Never' is PLAIN text — no span.dim (#2426
                        lesson: the status cell's dim identifies 'disabled'; a
                        Never-in-dim cell double-matched the e2e strict mode).
                        Clock: Date.now() per render — NOT App's skeleton-gated
                        `now` (that one ticks only while the Overview tab has a live
                        loading floor; on the keys tab it would freeze and the label
                        could read 'just now' forever after a reload surfaced a newer
                        stamp). Per-render freshness is the same semantics as the
                        sibling Expires cell (fmtExpiry's Date.now() default) and
                        formatRelativeTime's callers in the memory-sources panel. */}
                    <td>{(() => {
                      const lu = k.last_used_at
                      const rel = formatRelativeTime(lu, Date.now())
                      if (!rel) return 'Never'
                      return <span title={`Last used ${fmtTime(lu)}`}>{rel}</span>
                    })()}</td>
                    {/* #2426: Expires cell — absolute date · 'Never' when
                        null · amber 'in N days' at ≤14d · terminal 'expired'
                        (row-dim styling family) when past. Expired rows stay
                        listed (tombstone) and stay rotatable — rotate
                        re-applies the lifetime span with a fresh clock. */}
                    <td>{(() => {
                      const ex = fmtExpiry(k.expires_at)
                      // #2426: plain 'Never' / date text (no dim class — the
                      // status cell's dim identifies 'disabled'; the research
                      // pattern is an unadorned Never). Expiring/expired rows
                      // carry their own classes + title tooltip.
                      if (!ex.cls) return ex.text
                      return <span className={ex.cls} title={ex.title || undefined}>{ex.text}</span>
                    })()}</td>
                    <td>
                      {keyStatus === 'revoked' ? <span className="revoked">revoked</span>
                        : keyStatus === 'expired' ? <span className="expired">expired</span>
                        : keyStatus === 'disabled' ? <span className="dim">disabled</span>
                        : <span className="live">active</span>}
                    </td>
                    <td><span className="key-access-badge" data-key-access={accessLabel} data-key-write={perms.writeLabel} title={accessLabel === 'Custom' ? 'Custom scopes' : undefined}>Writes: {perms.writeLabel}</span></td>
                    <td><span className={perms.exhausted ? 'key-graph-badge exhausted' : 'key-graph-badge'} data-key-read={perms.readLabel} title={k.graph_id || graphLabel || undefined}>Reads: {perms.readLabel}</span></td>
                    <td>{!k.revoked_at && isOwnerAdmin && (
                      <span className="key-actions">
                        {/* #2246 (uniform rows): Rotate is available on EVERY
                            durable row (ADR-010 — no held row exists to be
                            rotate-only). Rotate mints the replacement first
                            (label carried over), revokes this one, and shows
                            the replacement once — it never installs into the
                            browser. */}
                        <button
                          className="ghost small key-rotate"
                          disabled={busy}
                          onClick={() => regenerateKey(k.id)}
                          aria-label={`Rotate key ${k.key_prefix || k.id?.slice(0, 8)}`}
                          title="Rotate key — creates a replacement and revokes this one"
                        >Rotate</button>
                        {/* #1148-ux review: on/off toggle (new keys default on) */}
                        <button
                          className="key-toggle"
                          role="switch"
                          aria-checked={keyStatus !== 'expired' && k.enabled !== false}
                          data-on={keyStatus !== 'expired' && k.enabled !== false}
                          disabled={keyStatus === 'expired'}
                          title={keyStatus === 'expired' ? 'Expired keys cannot be enabled — rotate to create a replacement' : undefined}
                          onClick={() => toggleKeyEnabled(k.id, k.enabled !== false)}
                          aria-label={`Toggle key ${k.key_prefix || k.id?.slice(0, 8)}`}
                        />
                        {/* #1148-ux review: trash = delete with confirmation
                            (revokeKey already confirm()s — the dialog names the
                            row so a one-click delete never kills an agent key
                            the user cannot identify, #2246) */}
                        <button
                          className="ghost small key-trash"
                          onClick={() => revokeKey(k.id)}
                          aria-label={`Delete key ${k.key_prefix || k.id?.slice(0, 8)}`}
                          title="Delete key"
                        ><TrashIcon /></button>
                      </span>
                    )}</td>
                  </tr>
                  )
                })}
              </tbody>
            </table>
            </div>
            <BackupsCard status={backupsStatus} count={(backupInfo && backupInfo.count) || null} />
            {advancedPermissions && isOwnerAdmin && (
              permData.config?.entitled === true ? (
                <OrgAgentsDirectoryPanel
                  permRequest={api}
                  orgId={permissionsOrgId}
                  graphs={graphs}
                  graphsStatus={graphsStatus}
                  selectedGraphId={effectivePermGraphId}
                  onSelectGraph={setPermGraphId}
                  spaces={permData.config?.spaces || []}
                  deletedSpaceIds={permData.deletedSpaceIds}
                  endpoints={permData.config?.public_endpoints || []}
                  issued={permissionsOrgId ? publicApiKeysByOrg[permissionsOrgId] ?? null : null}
                  setIssued={(next) => setPublicApiKeysByOrg((prev) => {
                    const cur = permissionsOrgId ? prev[permissionsOrgId] ?? null : null
                    const resolved = typeof next === 'function' ? next(cur) : next
                    return withIssuedKey(prev, permissionsOrgId, resolved)
                  })}
                  mutateConfig={permData.mutate}
                  version={permData.version}
                  configLoading={permData.loading || permData.spaceMutating}
                  configError={permData.error}
                  onReloadConfig={permData.reload}
                  pendingOrgAgentIds={permData.pendingOrgAgentIds}
                  orgAgentStatusOverrides={permData.orgAgentStatusOverrides}
                  orgAgentsVersion={permData.orgAgentsVersion}
                  orgAgentFeedback={permData.orgAgentFeedback}
                  runOrgAgentAction={permData.runOrgAgentAction}
                  onClearOrgAgentFeedback={permData.clearOrgAgentFeedback}
                  startOrgAgentsRead={permData.startOrgAgentsRead}
                  reconcileOrgAgentsRead={permData.reconcileOrgAgentsRead}
                  pendingRevokeEndpointIds={permData.pendingRevokeEndpointIds}
                  creatingPublicEndpoint={permData.creatingPublicEndpoint}
                  endpointFeedback={permData.endpointFeedback}
                  onClearEndpointFeedback={permData.clearEndpointFeedback}
                />
              ) : permData.error ? (
                <div className="card" style={{ marginTop: 16 }}>
                  <h3>Organization Agents &amp; Public Endpoints</h3>
                  <p className="error" role="alert">{permData.error}</p>
                  <button type="button" className="ghost small" onClick={permData.reload}>Retry</button>
                </div>
              ) : permData.loading && !permData.config ? (
                <p className="dim small" role="status" style={{ marginTop: 16 }}>
                  Loading Organization agents &amp; public endpoints…
                </p>
              ) : null
            )}
          </section>
        )}

        {effectiveAccessSubTab === 'graphs' && (
          <section>
            <div className="row" style={{ flexWrap: 'wrap', gap: 10 }}>
              <h2>{advancedPermissions ? 'Graphs & Spaces' : 'Graphs'}</h2>
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                {isOwner && authMode === 'session' && (
                  <button
                    type="button"
                    className="ghost small"
                    data-export-org-btn="true"
                    onClick={() => openExportDialog(null)}
                  >
                    Export organization
                  </button>
                )}
              {authMode === 'session' ? (
                tierCreateLocked(team && team.tier) ? (
                  /* C7 indicator 5: free/anon create is locked with the 🔒
                     + upgrade CTA (the server's 402 tier gate blocks
                     free/anon — _GRAPH_TIER_BLOCKED; solo is NOT locked,
                     pricing.json max_graphs=2 with a 409 quota gate). */
                  <span className="dim small">
                    <LockIcon /> Your plan includes {team && team.max_graphs} graph
                    {(team && team.max_graphs) !== 1 ? 's' : ''} —{' '}
                    {/* #4386: this was a raw <button onClick={upgrade}> — an
                        ENABLED control that silently did nothing when the
                        server resolved no checkout price id. It also ignored a
                        PARTIAL catalog: `upgrade()` targets the pro-default
                        `checkout_price_id`, so a solo-only deployment left the
                        button dead while solo was purchasable. It now renders
                        the honest control off the NEXT purchasable plan (like
                        the Billing grid and the node nudge): a real checkout,
                        or a DISABLED control carrying the reason. */}
                    <UpgradeCta
                      priceId={graphUpgradePriceId}
                      anyConfigured={Object.keys(team?.checkout_price_ids || {}).length > 0}
                      onUpgrade={() => upgradeToPrice(graphUpgradePriceId)}
                      pending={checkoutPending}
                      className="ghost"
                      label="Upgrade to add more."
                    />
                    {LIMIT_CONTACT}
                  </span>
                ) : (
                  <div className="inline-form">
                    <input
                      placeholder="New graph name"
                      aria-label="New graph name"
                      value={newGraphName}
                      onChange={(e) => setNewGraphName(e.target.value)}
                      onKeyDown={(e) => e.key === 'Enter' && createGraph()}
                    />
                    <button onClick={createGraph} disabled={busy || !newGraphName.trim()}>+ Create</button>
                  </div>
                )
              ) : (
                <span className="dim small">Sign in required</span>
              )}
              </div>
            </div>
            {/* #2308: free/anon (tierCreateLocked) SKIP the meter — the 🔒
                "Your plan includes 1 graph" line + upgrade CTA right above
                already states the cap; "1/1 graphs used" would restate it
                in the same screenful. Solo (2) / pro (∞) have no lock line,
                so the meter stays there. Gated on the LIVE tier so a
                mid-session upgrade (checkout poll → refreshTeam → setTeam)
                restores the meter without a reload. */}
            {authMode === 'session' && graphsStatus === 'ok' && graphsLoaded
              && !tierCreateLocked(team && team.tier) && (
              /* C7 indicator 1: the graph-count meter (used · cap).
                 max_graphs null → ∞ (pro/team); solo=2 shows used/total.
                 The server's 409 cap-reject is authoritative. */
              <p className="dim small" aria-label="Graph usage meter">
                {graphsMeter(sortedGraphRows(graphs), team && team.max_graphs).label}
              </p>
            )}
            <div className="graphs-table-wrap">
            <table>
              <thead><tr><th scope="col">Name</th><th scope="col">Kind</th><th scope="col">Status</th><th scope="col">Keys</th><th scope="col">Last backup</th><th scope="col">Recording</th><th scope="col">Memory injection</th><th scope="col"><span className="sr-only">Actions</span></th></tr></thead>
              <tbody>
                {graphsStatus === 'loading' && authMode === 'session' && <tr><td colSpan="8" className="dim">Loading graphs…</td></tr>}
                {graphsStatus === 'denied' && <tr><td colSpan="8" className="dim">Graph list is only visible to members.</td></tr>}
                {graphsStatus === 'error' && <tr><td colSpan="8" className="dim">Couldn't load graphs — check your connection and try again.</td></tr>}
                {graphsStatus === 'ok' && graphs.length === 0 && <tr><td colSpan="8" className="dim">No graphs yet — create your first one above.</td></tr>}
                {graphsStatus === 'ok' && sortedGraphRows(graphs).map((g) => (
                  <tr key={g.graph_id} className={confirmDeleteId === g.graph_id ? 'graph-delete-arm' : undefined}>
                    <td>
                      {editingGraphId === g.graph_id ? (
                        /* #2701: inline rename (mirrors the API-Keys ✏️
                        edit: Enter/blur commits via renameGraph, Escape
                        cancels via graphRenameCancelRef). Owner/admin-only
                        (rename is owner/admin-managed server-side). */
                        <input
                          autoFocus
                          className="graph-name-input"
                          value={editingGraphName}
                          placeholder="Graph name"
                          aria-label={`Rename graph ${g.name || g.graph_id}`}
                          onChange={(e) => setEditingGraphName(e.target.value)}
                          onKeyDown={(e) => {
                            if (e.key === 'Enter') { e.preventDefault(); e.target.blur() }
                            if (e.key === 'Escape') { graphRenameCancelRef.current = true; setEditingGraphId(null); e.target.blur() }
                          }}
                          onBlur={() => {
                            if (graphRenameCancelRef.current) { graphRenameCancelRef.current = false; return }
                            renameGraph(g.graph_id, editingGraphName)
                          }}
                        />
                      ) : (
                        <span className="graph-name">
                          <code>{g.name}</code>
                          {isOwnerAdmin && (
                            <button
                              className="ghost small graph-rename"
                              onClick={() => { graphRenameCancelRef.current = false; setEditingGraphId(g.graph_id); setEditingGraphName(g.name || '') }}
                              aria-label={`Rename graph ${g.name || g.graph_id}`}
                              title="Rename graph"
                            ><PencilIcon /></button>
                          )}
                        </span>
                      )}
                    </td>
                    <td>{g.kind}</td>
                    <td>{g.status === 'active' ? 'active' : <span className="revoked">{g.status}</span>}</td>
                    <td>
                      {graphKeysSuppressed(g) ? (
                        /* #2306 (revised #17295): only a row with no bindable
                        real id (the derived literal 'default' sentinel)
                        suppresses the Keys cell and points at the API Keys
                        tab. A real-ID default row reports its bound count and
                        opens its per-graph panel like any custom row. */
                        <span className="default-keys-cell" title="This graph has no bindable id yet — Organization-wide keys are managed on the API Keys tab.">
                          <span className="dim" aria-hidden="true">—</span>{' '}
                          <button
                            type="button"
                            className="ghost small"
                            onClick={() => setTab('keys')}
                            aria-label="This graph has no bindable id yet — manage Organization-wide keys on the API Keys tab"
                          >
                            API Keys tab
                          </button>
                        </span>
                      ) : (
                        g.key_count != null ? g.key_count : '—'
                      )}
                    </td>
                    <GraphBackupCell g={g} summary={graphBackups} status={backupsStatus} backupsEnabled={teamBackupsEnabled(team)} />
                    {/* #2650: per-graph session-recording override. Owner/admin
                        get the three-state control (on / off / inherit — the
                        server's strict true|false|null body); every member
                        sees the honest read-only value. The server 403s a
                        non-owner write, so the control is gated by the same
                        role the PATCH requires — the UI lock mirrors, never
                        precedes, the API. The default graph is settable too
                        (recording is per-graph, incl. graph 0). */}
                    <td>
                      {isOwnerAdmin ? (
                        <select
                          className="graph-recording-select"
                          value={graphRecordingState(g)}
                          data-recording-state={graphRecordingState(g)}
                          aria-label={`Session recording for graph ${g.name || g.graph_id}`}
                          onChange={(e) => setGraphRecording(g.graph_id, e.target.value)}
                        >
                          <option value="inherit">Inherit</option>
                          <option value="on">On</option>
                          <option value="off">Off</option>
                        </select>
                      ) : (
                        <span
                          className="dim small"
                          title="Only owners and admins can change per-graph session recording."
                        >
                          {graphRecordingLabel(g)}
                        </span>
                      )}
                    </td>
                    {/* #15816: per-graph automatic memory injection override.
                        Subject to the Organization ceiling: when team.auto_inject
                        is false, the control is disabled with a tooltip naming
                        the Organization switch while preserving the stored value. */}
                    <td>
                      {isOwnerAdmin ? (
                        <span
                          title={teamAutoInjectEnabled(team)
                            ? undefined
                            : 'Disabled at the Organization level (Settings → Integrations)'}
                        >
                          <select
                            className="graph-recording-select"
                            value={graphAutoInjectState(g)}
                            data-auto-inject-state={graphAutoInjectState(g)}
                            aria-label={`Memory injection for graph ${g.name || g.graph_id}`}
                            disabled={!teamAutoInjectEnabled(team)}
                            onChange={(e) => setGraphAutoInject(g.graph_id, e.target.value)}
                          >
                            <option value="inherit">Inherit</option>
                            <option value="on">On</option>
                            <option value="off">Off</option>
                          </select>
                        </span>
                      ) : (
                        <span
                          className="dim small"
                          title={teamAutoInjectEnabled(team)
                            ? 'Only owners and admins can change per-graph memory injection.'
                            : 'Disabled at the Organization level (Settings → Integrations)'}
                        >
                          {graphAutoInjectLabel(g, teamAutoInjectEnabled(team))}
                        </span>
                      )}
                    </td>
                    <td className="graph-actions">
                      <button
                        className="ghost small"
                        onClick={(e) => loadGraphPacks(g.graph_id, e.currentTarget)}
                        aria-label={`Configured packs for graph ${g.name || g.graph_id}`}
                      >
                        Packs
                      </button>
                      {isOwnerAdmin && canManageGraphKeys(g) && (
                        <button
                          type="button"
                          className="ghost small"
                          data-inline-create-key={g.graph_id}
                          onClick={() => openNewKeyModal({ graph: g })}
                          aria-label={`Create key for graph ${g.name || g.graph_id}`}
                        >
                          + Create key
                        </button>
                      )}
                      {canManageGraphKeys(g) && (
                        <button
                          className="ghost small"
                          onClick={() => openGraphPanel(graphKeyApiId(g))}
                          aria-expanded={panelGraphId === graphKeyApiId(g)}
                          aria-label={`Manage keys for graph ${g.name}`}
                        >
                          {panelGraphId === graphKeyApiId(g) ? 'Close' : 'Keys'}
                        </button>
                      )}
                      {isOwner && authMode === 'session' && (
                        <button
                          type="button"
                          className="ghost small"
                          data-export-graph={g.graph_id}
                          onClick={() => openExportDialog(g)}
                          aria-label={`Export graph ${g.name || g.graph_id}`}
                        >
                          Export
                        </button>
                      )}
                      {/* #2701: trash = delete with a TYPE-TO-CONFIRM modal.
                          graphCanDelete(g) gates enablement — the default
                          graph's 🗑 renders DISABLED with the reason (its row
                          is the org's only undeletable graph; the server 403s
                          it as a code guard — the UI lock mirrors, never
                          precedes, the API). */}
                      {isOwnerAdmin && (
                        /* #2701: disabled buttons swallow native title
                           tooltips in major browsers — wrap the locked 🗑
                           in a span carrying the reason so the "why" is
                           still discoverable on hover (aria-label covers AT). */
                        <span
                          className="graph-trash-wrap"
                          title={graphCanDelete(g)
                            ? 'Delete graph — moves it to Trash'
                            : "The default graph can't be deleted"}
                        >
                        <button
                          className="ghost small graph-trash"
                          disabled={!graphCanDelete(g) || graphBusy}
                          aria-disabled={!graphCanDelete(g)}
                          aria-label={graphCanDelete(g)
                            ? `Delete graph ${g.name}`
                            : "The default graph can't be deleted"}
                          onClick={() => {
                            if (!graphCanDelete(g)) return
                            setDeleteConfirmTyped('')
                            // #8670 (a11y): capture the trigger for the restore
                            // half of the containment set.
                            rememberFocusedTrigger(graphDeleteRestoreRef)
                            setConfirmDeleteId(g.graph_id)
                            setError('')
                          }}
                        ><TrashIcon /></button>
                        </span>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            </div>
            {/* #2701: type-to-confirm delete modal. Open only for a
                deletable (custom) row — the default graph's 🗑 is disabled.
                The gate is the literal word 'delete' typed by hand
                (deleteConfirmTyped) — a strong accidental-delete deterrent
                on top of the 7-day Trash recovery window. Failure keeps the
                modal open (armed retry) and lands the reason in the
                page-level banner (#2301). */}
            {graphDeleteArmed && (() => {
              const dg = graphs.find((x) => x.graph_id === confirmDeleteId)
              if (!dg) return null
              const typedOk = deleteTypedMatches(deleteConfirmTyped)
              return (
                <div className="modal-backdrop" onClick={() => { if (!graphBusy) graphDeleteClose() }}>
                  <div className="modal graph-delete-modal" role="dialog" aria-modal="true" aria-label="Delete graph" onClick={(e) => e.stopPropagation()}
                       ref={graphDeleteDialogRef}
                       tabIndex={-1}
                       onKeyDown={(e) => {
                         // #8670: APG modal containment (same pair as the #2577
                         // dialogs) — Tab wrapped at the boundary so the keyboard
                         // cannot leave the card, on top of the inert background.
                         if (e.key === 'Tab') { if (containTabFocus(e.currentTarget, { shiftKey: e.shiftKey })) e.preventDefault() }
                       }}>
                    <h3>Delete {dg.name || dg.graph_id}?</h3>
                    <p className="danger-note">This is destructive and permanent — think before you confirm.</p>
                    <ul className="dim small">
                      <li><strong>Keys are revoked immediately</strong> — applications using {dg.name || 'this graph'}'s keys stop working now.</li>
                      <li>The graph moves to <strong>Trash</strong>, where you can restore it for {TRASH_GRACE_DAYS} days.</li>
                      <li>After {TRASH_GRACE_DAYS} days, the graph <strong>and its backups are permanently erased</strong>.</li>
                    </ul>
                    <p className="dim small" style={{ margin: '0.6rem 0 0.4rem' }}>
                      Type <code>delete</code> to confirm:
                    </p>
                    <input
                      autoFocus
                      className="delete-confirm-input"
                      value={deleteConfirmTyped}
                      aria-label="Type delete to confirm"
                      onChange={(e) => setDeleteConfirmTyped(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter' && typedOk && !graphBusy) { e.preventDefault(); deleteGraphRow(dg.graph_id) }
                        if (e.key === 'Escape' && !graphBusy) { graphDeleteClose() }
                      }}
                    />
                    <div className="new-key-actions" style={{ marginTop: '0.8rem' }}>
                      <button className="ghost" disabled={graphBusy} onClick={() => graphDeleteClose()}>Cancel</button>
                      <button
                        className="danger"
                        disabled={!typedOk || graphBusy}
                        onClick={() => deleteGraphRow(dg.graph_id)}
                      >{graphBusy ? 'Deleting…' : 'Delete graph'}</button>
                    </div>
                  </div>
                </div>
              )
            })()}
            {/* #2304 trash (owner/admin): deleted custom graphs inside the
                7-day recovery window. Purged rows never appear; legacy
                tombstones (no deleted_at) show as past-window until the
                purge cadence clears them. */}
            {isOwnerAdmin && trash.length > 0 && (
              <details className="trash-section" open={false}>
                <summary aria-label={`Trash, ${trash.length} item${trash.length === 1 ? '' : 's'}`}>
                  <TrashIcon /> Trash ({trash.length}) — deleted graphs are kept {TRASH_GRACE_DAYS} days, then permanently erased
                </summary>
                {trashMsg && <div className="error banner">{trashMsg}</div>}
                {trashStatus === 'error' && <p className="dim small">Couldn't load trash — check your connection and try again.</p>}
                <table>
                  <thead><tr><th>Name</th><th>Deleted</th><th>Recovery</th><th><span className="sr-only">Actions</span></th></tr></thead>
                  <tbody>
                    {sortedTrashRows(trash).map((t) => {
                      // #2465: past-window + legacy rows are NOT restorable
                      // (server 410s them — pending permanent erasure). Show
                      // Inspect only, so the UI never offers a restore that
                      // the server refuses.
                      const restorable = !!(t.deleted_at && trashDaysLeft(t.deleted_at) > 0)
                      return (
                      <tr key={t.graph_id} className={confirmRestoreId === t.graph_id ? 'graph-delete-arm' : undefined}>
                        <td><code>{t.name}</code></td>
                        <td>{t.deleted_at ? fmtTime(t.deleted_at) : '—'}</td>
                        <td className="dim small">{trashEraseLabel(t.deleted_at)}</td>
                        <td>
                          {confirmRestoreId === t.graph_id ? (
                            <span className="graph-del-confirm">
                              Restore {t.name}? Its keys stay revoked — you'll mint fresh keys after.{' '}
                              <button className="ghost small" disabled={graphBusy} onClick={() => restoreTrashRow(t.graph_id)}>Restore</button>{' '}
                              <button className="ghost small" disabled={graphBusy} onClick={() => setConfirmRestoreId(null)}>Cancel</button>
                            </span>
                          ) : (
                            <>
                              {restorable && (
                                <button
                                  className="ghost small"
                                  disabled={graphBusy}
                                  onClick={() => { setConfirmRestoreId(t.graph_id); setTrashMsg('') }}
                                  aria-label={`Restore graph ${t.name}`}
                                >
                                  Restore
                                </button>
                              )}
                              {restorable && ' '}
                              <button
                                className="ghost small"
                                disabled={graphBusy}
                                onClick={() => inspectTrashRow(t.graph_id)}
                                aria-expanded={trashInspectId === t.graph_id}
                                aria-label={`Inspect graph ${t.name}`}
                              >
                                Inspect
                              </button>
                            </>
                          )}
                        </td>
                      </tr>
                      )
                    })}
                  </tbody>
                </table>
                {trashInspectId && trashInspect && trashInspect.graph_id === trashInspectId && (
                  <div className="graph-key-panel" aria-label={`Inspect ${trashInspect.name || trashInspectId}`}>
                    <div className="graph-key-panel-head">
                      <strong>Inspect {trashInspect.name || trashInspectId}</strong>
                      <button className="ghost small" onClick={() => { setTrashInspectId(null); setTrashInspect(null) }}>Close</button>
                    </div>
                    {(() => {
                      // #2565 (re-audit P3): the rescue copy must match what
                      // the server will actually do for THIS row. Past-window
                      // + legacy rows are NOT restorable (server 410s them) —
                      // the panel must not promise "restore brings everything
                      // back". Restore also never pulls archives (separate
                      // POST /v1/backups step) and a partially-deleted row
                      // restores as an empty graph.
                      const trow = trash.find((x) => x.graph_id === trashInspectId)
                      const rowRestorable = !!(trow && trow.deleted_at && trashDaysLeft(trow.deleted_at) > 0)
                      return (
                        <>
                          <p className="dim small">
                            {rowRestorable
                              ? 'Rescue view — restore brings the graph\'s live state back. Backup archives are restored separately (a partially-deleted graph restores as an empty graph).'
                              : 'Past the recovery window — this graph is pending permanent erasure and cannot be restored. The archives below are its last remaining artifacts.'}
                          </p>
                          <ul className="dim small">
                            <li>Deleted: {trashInspect.deleted_at ? fmtTime(trashInspect.deleted_at) : '—'}</li>
                            <li>Restorable archives: {trashInspect.archive_count != null ? trashInspect.archive_count : 0}</li>
                            {/* #3103 DECISION — this line deliberately keeps the
                                ENGINE terms, and must NOT be swept to the #2361
                                memories anchor. The numbers are the backup
                                ARTIFACT's own counts (latest_backup.node_count /
                                edge_count): every data node the dump projection
                                carries — Points INCLUDING operators, Session
                                nodes, capture receipts — minus the three
                                export-skip bookkeeping labels. That is NOT the
                                memory count: the Memories card reads
                                team.point_count, the :Point-only, demo-excluded
                                count, which INCLUDES operator Points (operators
                                ARE :Point; the non-operator filter belongs to
                                the separate "Nodes used" metric, #4331). That
                                the card therefore counts operators as
                                "Memories" is a separate observation, filed as
                                #8573 — not settled by this decision.
                                Relabelling would assert a number that is not the
                                memory count — the exact false-equivalence the
                                billing cards already avoid (Nodes used from the
                                server node metric vs Memories from point_count,
                                #4331). The sibling edge count has no user-facing
                                anchor at all (#2361 anchored only the stored
                                object), so relabelling the node half alone would
                                MIX two vocabularies in one phrase — worse than
                                today. Pinned by the #3103 test in
                                overview.test.js — read it before relabelling.
                                OVERRIDES: sweep-every-user-facing-surface-to-the-
                                anchor (#2361) — deliberately NOT applied here,
                                this panel is an artifact-side diagnostic. */}
                            {trashInspect.latest_backup ? (
                              <li>
                                Latest backup:{' '}
                                {trashInspect.latest_backup.created_at ? fmtTime(trashInspect.latest_backup.created_at) : 'recently'}
                                {trashInspect.latest_backup.node_count != null
                                  ? ` · ${trashInspect.latest_backup.node_count.toLocaleString()} nodes / ${trashInspect.latest_backup.edge_count != null ? trashInspect.latest_backup.edge_count.toLocaleString() : '?'} edges`
                                  : ''}
                              </li>
                            ) : trashInspect.archive_count > 0 ? (
                              // #2469: archives exist but no readable manifest
                              // (dump-only runs / crash window) — say so honestly.
                              <li>Backups exist — no readable manifest for details.</li>
                            ) : (
                              <li>No backups yet for this graph.</li>
                            )}
                          </ul>
                          <p className="dim small">
                            {rowRestorable
                              ? `After ${TRASH_GRACE_DAYS} days, the graph and its backups are permanently erased.`
                              : 'Kept only until the operator purge runs — nothing here can be restored.'}
                          </p>
                        </>
                      )
                    })()}
                  </div>
                )}
              </details>
            )}
            {panelGraphId && (
              <div className="graph-key-panel" aria-label={`Keys for ${graphNameFor(panelGraphId) || 'graph'}`}>
                <div className="graph-key-panel-head">
                  <strong>Keys for {graphNameFor(panelGraphId) || 'this graph'}</strong>
                  <button className="ghost small" onClick={closeGraphPanel}>Close</button>
                </div>
                {!isOwnerAdmin && <p className="dim small">Only owners and admins can manage graph keys.</p>}
                {isOwnerAdmin && (
                  <div className="inline-form">
                    <input
                      placeholder="Key label (optional)"
                      aria-label="New graph key label"
                      value={graphKeyName}
                      onChange={(e) => setGraphKeyName(e.target.value)}
                      onKeyDown={(e) => e.key === 'Enter' && mintGraphKey()}
                    />
                    <button className="ghost small" onClick={mintGraphKey} disabled={graphBusy}>+ Mint key</button>
                  </div>
                )}
                {graphMsg && <div className="error banner">{graphMsg}</div>}
                {panelKeysStatus === 'loading' && <p className="dim small">Loading keys…</p>}
                {panelKeysStatus === 'error' && <p className="dim small">Couldn't load keys — try again.</p>}
                {panelKeysStatus === 'ok' && panelKeys.length === 0 && (
                  // #2307: role-aware empty copy — the "mint one above" line
                  // is only truthful next to the owner/admin mint form; members
                  // (no mint control) get who-can-create instead.
                  <p className="dim small">{graphKeyPanelEmptyLine(isOwnerAdmin)}</p>
                )}
                {panelKeysStatus === 'ok' && panelKeys.length > 0 && (
                  <div className="members-table-wrap" tabIndex={0} role="region" aria-label="Graph keys table">
                  <table>
                    <thead><tr><th scope="col">Name</th><th scope="col">Prefix</th><th scope="col">Created</th><th scope="col">Status</th><th scope="col"><span className="sr-only">Actions</span></th></tr></thead>
                    <tbody>
                      {panelKeys.map((k) => (
                        <tr key={k.id || k.key_id} className={k.revoked_at ? 'row-dim' : undefined}>
                          <td>{k.name ? <span className="key-name">{k.name}</span> : <span className="dim">—</span>}</td>
                          <td><code>{k.key_prefix || (k.id || '').slice(0, 12)}</code></td>
                          <td>{fmtTime(k.created_at || k.createdAt)}</td>
                          <td>{k.revoked_at ? <span className="revoked">revoked</span> : <span>active</span>}</td>
                          <td>
                            {!k.revoked_at && isOwnerAdmin && (
                              <button
                                className="ghost small"
                                disabled={graphBusy}
                                onClick={() => revokePanelKey(k.id || k.key_id)}
                                aria-label={`Revoke key ${k.key_prefix || (k.id || '').slice(0, 8)}`}
                              >
                                Revoke
                              </button>
                            )}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                  </div>
                )}
              </div>
            )}
            {advancedPermissions && isOwnerAdmin && (
              <SpacesAccessPanel
                config={permData.config}
                loading={permData.loading}
                mutating={permData.mutating || permData.matrixSave.saving}
                mutationError={permData.spaceMutationError}
                error={permData.error}
                graphs={graphs}
                graphsStatus={graphsStatus}
                selectedGraphId={effectivePermGraphId}
                onSelectGraph={setPermGraphId}
                mutate={permData.mutate}
                onReload={permData.reload}
              />
            )}
          </section>
        )}

        {effectiveAccessSubTab === 'people' && (
          <section>
            <div className="row">
              <h2>{advancedPermissions ? 'People & Groups' : 'Collaborators'}</h2>
              {isOwnerAdmin && (
                <div className="inline-form">
                  <input
                    type="email"
                    placeholder="member@example.com"
                    aria-label="Member email"
                    value={inviteEmail}
                    onChange={(e) => setInviteEmail(e.target.value)}
                  />
                  <select value={inviteRole} onChange={(e) => setInviteRole(e.target.value)} aria-label="Invite role">
                    <option value="member">member</option>
                    <option value="admin">admin</option>
                  </select>
                  <button onClick={inviteMember} disabled={busy || !inviteEmail.includes('@')}>Invite</button>
                </div>
              )}
            </div>
            {!isOwnerAdmin && (
              <p className="dim small">Only owners and admins can manage members.</p>
            )}
            {/* #1875: Pro CAN invite up to capacity — the notice is only
                for Free/Solo (the old copy rendered for Pro too and
                contradicted the working invite form). */}
            {/* #4392: the upsell is IN-PRODUCT. It used to be a link to
                https://tortoise.premiselabs.co/product.html#pricing — a
                brochure, and a dead one: that host 301s product.html to '/',
                so '#pricing' was never reached (the same finding that made
                #4335 re-pin the compare link to '#pricing-section'). The
                control lands on the Billing tab, which owns plan management
                and states the truth in every state — a real checkout on the
                Builder/Team card when the server resolved that price id, the
                disabled control carrying the reason during a catalog outage,
                and the portal for a PAYING Solo org (checkout 409s on an
                active subscription, #4639). The notice names no checkout
                target of its own on purpose: the next purchasable step up
                from Free is Solo, which does NOT lift the member cap
                (pricing.json max_users_per_team: free/solo 1, pro 2) — an
                inline checkout here could sell a tier that leaves the gate
                shut. The plan grid prints each tier's collaborator limit, so
                the tier that actually unblocks invites is chosen on the
                surface that can show why. */}
            {team && team.tier !== 'pro' && team.tier !== 'team' && isOwnerAdmin && (
              <p className="dim small">Invites require the Builder or Team tier — <button type="button" className="ghost small" onClick={() => setTab('billing')}>Choose a plan</button>.{LIMIT_CONTACT}</p>
            )}
            <div className="members-table-wrap" tabIndex={0} role="region" aria-label="Members table">
            <table>
              <thead><tr><th>Email / User</th><th>Role</th><th>Status</th><th></th></tr></thead>
              <tbody>
                {membersStatus === 'loading' && authMode === 'session' && <tr><td colSpan="4" className="dim">Loading members…</td></tr>}
                {membersStatus === 'denied' && <tr><td colSpan="4" className="dim">Member list is only visible to owners and admins.</td></tr>}
                {membersStatus === 'error' && <tr><td colSpan="4" className="dim">Couldn't load members — check your connection and try again.</td></tr>}
                {membersStatus === 'ok' && members.length === 0 && <tr><td colSpan="4" className="dim">No members yet.</td></tr>}
                {membersStatus === 'ok' && members.map((m) => {
                  const invited = m.status === 'invited'
                  return (
                    <tr key={m.user_id || m.email}>
                      <td><code>{m.email || m.user_id}</code></td>
                      <td>
                        {m.role}
                        {isOwnerAdmin && !invited && m.role !== 'owner' && (
                          <button
                            className="ghost small"
                            onClick={() => changeRole(m.user_id, m.role === 'admin' ? 'member' : 'admin')}
                          >
                            {m.role === 'admin' ? '→ member' : '→ admin'}
                          </button>
                        )}
                      </td>
                      <td>{invited ? <span className="revoked">pending invite</span> : <span className="live">active</span>}</td>
                      <td>{isOwnerAdmin && !invited && m.role !== 'owner' && <button className="ghost small" onClick={() => removeMember(m.user_id)}>Remove</button>}</td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
            </div>
            {advancedPermissions && isOwnerAdmin && (
              permData.config?.entitled === true ? (
                <PeopleGroupsMatrixPanel
                  permRequest={api}
                  orgId={permissionsOrgId}
                  graphs={graphs}
                  graphsStatus={graphsStatus}
                  spaces={permData.config?.spaces || []}
                  members={membersStatus === 'ok' ? members : []}
                  version={permData.version}
                  configLoading={permData.loading || permData.spaceMutating}
                  configError={permData.error}
                  onReloadConfig={permData.reload}
                  matrixSave={permData.matrixSave}
                  runMatrixSave={permData.runMatrixSave}
                  onClearMatrixSaveStatus={permData.clearMatrixSaveStatus}
                  groupMutating={permData.groupMutating}
                  deletedGroupIds={permData.deletedGroupIds}
                  groupsVersion={permData.groupsVersion}
                  groupFeedback={permData.groupFeedback}
                  runGroupMutation={permData.runGroupMutation}
                  onClearGroupFeedback={permData.clearGroupFeedback}
                />
              ) : permData.error ? (
                <div className="card" style={{ marginTop: 16 }}>
                  <h3>Groups &amp; Permissions Matrix</h3>
                  <p className="error" role="alert">{permData.error}</p>
                  <button type="button" className="ghost small" onClick={permData.reload}>Retry</button>
                </div>
              ) : permData.loading && !permData.config ? (
                <p className="dim small" role="status" style={{ marginTop: 16 }}>
                  Loading groups &amp; permissions matrix…
                </p>
              ) : null
            )}
          </section>
        )}

        {effectiveAccessSubTab === 'activity' && advancedPermissions && isOwnerAdmin && (
          <section>
            <h2>Activity &amp; Effective Access</h2>
            <AccessActivityPanel
              permRequest={api}
              orgId={permissionsOrgId}
              graphs={graphs}
              graphsStatus={graphsStatus}
              members={membersStatus === 'ok' ? members : []}
              pendingQuarantineCount={permData.pendingQuarantineCount || 0}
              mutateConfig={permData.mutate}
              version={permData.version}
              pendingQuarantineIds={permData.pendingQuarantineIds}
              resolvedQuarantineIds={permData.resolvedQuarantineIds}
              quarantineVersion={permData.quarantineVersion}
              quarantineFeedback={permData.quarantineFeedback}
              onClearQuarantineFeedback={permData.clearQuarantineFeedback}
              onQuarantineCountChange={permData.syncPendingQuarantineCount}
            />
          </section>
        )}
          </div>
        )}

        {tab === 'map' && team && (
          <MapView
            key={currentOrgId || orgIdRef.current || team.org_id || team.id || 'no-org'}
            orgId={currentOrgId || orgIdRef.current || team.org_id || team.id || ''}
            graphs={graphs}
            graphsStatus={graphsStatus}
            onRetryGraphs={() => loadGraphs(currentOrgId || orgIdRef.current || team.org_id || team.id || '')}
            initialRoute={mapRoute}
            onOpenPacks={loadGraphPacks}
            onNavigateHash={(nextHash) => {
              const parsed = parseMapHash(nextHash)
              if (parsed) setMapRoute(parsed)
              if (window.location.hash !== nextHash) {
                // pushState never fires hashchange/popstate, so never arm
                // programmaticTabChangeRef here.
                window.history.pushState({ tab: 'map' }, '', nextHash)
              }
            }}
            onOpenDataSources={() => {
              goTab('settings', { settingsSection: 'integrations' })
            }}
            onSourcesRendered={handleSourcesRendered}
            sourcesProps={{
              state: currentOrgOnboarding,
              sessions,
              sessionsOn: !!(currentOrgOnboarding && currentOrgOnboarding.session_recording),
              sessionsLoading: onboardingLoading,
              sessionsLoaded,
              onRetrySessions: retrySessions,
              selectedSessionId,
              onViewSession: fetchSessionDetail,
              onClearSessionDetail: clearSessionDetail,
              sessionDetail,
              detailLoading,
              sessionDetailError,
              onDeleteSession: deleteCapturedSession,
              deletingSessionId: sessionDeletingId,
              sessionsActionError,
              onClearSessionsActionError: () => setSessionsActionError(null),
              onOpenIntegrations: () => goTab('settings', { settingsSection: 'integrations' }),
            }}
          />
        )}

        {(() => {
          const exportTargetOrgId = exportDialog.orgId || permissionsOrgId
          const exportTargetTeam = teams.find((x) => x.org_id === exportTargetOrgId)
          const exportTargetOrgName = exportTargetTeam?.org_name || exportTargetTeam?.name || exportDialog.orgName || currentOrgName
          const exportIsOwner = exportTargetTeam
            ? exportTargetTeam.role === 'owner'
            : (exportDialog.orgId && teams.length === 0 ? true : isOwner)
          return (
        <ExportDialog
          open={exportDialogVisible}
          dialogRef={exportDialogRef}
          orgId={exportTargetOrgId}
          orgName={exportTargetOrgName}
          graphId={exportDialog.graphId}
          graphName={exportDialog.graphName}
          initialFormat={exportDialog.format}
          initialLiveOnly={exportDialog.liveOnly}
          initialExcludeEpisodic={exportDialog.excludeEpisodic}
          isOwner={exportIsOwner}
          busy={exportDialog.busy}
          error={exportDialog.error}
          notice={exportDialog.notice}
          onClose={() => {
            if (!exportDialog.busy) {
              setExportDialog((prev) => ({ ...prev, open: false, error: '', notice: '' }))
              deferRestoreFocus(exportDialogRestoreRef, {
                fallback: () => {
                  if (typeof document === 'undefined') return
                  const selectors = [
                    'main [role="tab"][aria-selected="true"]',
                    'main h2[tabindex="-1"]',
                    'main h3[tabindex="-1"]',
                    'main button:not([disabled])',
                    'header nav button.active',
                  ]
                  for (const sel of selectors) {
                    const candidate = document.querySelector(sel)
                    if (
                      candidate
                      && candidate.isConnected
                      && !candidate.disabled
                      && typeof candidate.focus === 'function'
                    ) {
                      candidate.focus()
                      return
                    }
                  }
                },
              })
            }
          }}
          onStartExport={runExportRequest}
        />
          )
        })()}

        {/* #2728: the Configured-packs dialog. Rendered at the App root (NOT
            inside the Settings tab or the Graphs tab) because BOTH entry
            points open it and a tab switch must not unmount an open dialog. */}
        <PacksModal
          graphId={packsGraphId}
          dialogRef={packsDialogRef}
          graphName={graphLabel(graphs.find((g) => g.graph_id === packsGraphId))}
          status={packsStatus}
          body={packsBody}
          draft={packsDraft}
          error={packsError}
          notice={packsNotice}
          saving={packsSaving}
          addNs={packsAddNs}
          canManage={isOwnerAdmin}
          onClose={closePacksModal}
          onReload={() => loadGraphPacks(packsGraphId)}
          onSave={saveGraphPacks}
          onToggle={(ns) => setPacksDraft((d) => toggleDraftStatus(d, ns))}
          onRemove={(ns) => setPacksDraft((d) => removeFromDraft(d, ns))}
          onAddNsChange={setPacksAddNs}
          onAdd={() => {
            setPacksDraft((d) => addToDraft(d, packsAddNs))
            setPacksAddNs('')
          }}
        />

        {!revealKeyDeferred && (
          <>
            {revealKeyReveal && (
              /* C7 indicator 2: the ONE-TIME reveal modal. Mounted at the App
                 root (not inside the Graphs tab) so browser Back/Forward never
                 unmounts the dialog or orphans its inert containment, and
                 serialized behind any already-open blocking modal via
                 `revealKeyDeferred` so concurrent creation cannot mutually lock
                 two dialogs. #4370: gated on the DERIVED non-empty string. */
              <div className="modal-backdrop"
                   onPointerDown={(e) => {
                     revealBackdropPressRef.current = !(e.target && e.target.closest && e.target.closest('.modal'))
                   }}
                   onClick={() => {
                     if (revealBackdropPressRef.current) {
                       revealBackdropPressRef.current = false
                       closeRevealKey()
                     }
                   }}>
                <div className="modal" role="dialog" aria-modal="true" aria-label="New key — shown once"
                     ref={revealKeyDialogRef}
                     tabIndex={-1}
                     onClick={(e) => e.stopPropagation()}
                     onKeyDown={(e) => {
                       if (e.key === 'Tab') { if (containTabFocus(e.currentTarget, { shiftKey: e.shiftKey })) e.preventDefault() }
                       else if (e.key === 'Escape') closeRevealKey()
                     }}>
                  <h2>{revealKey.title}</h2>
                  <p className="dim small">Your new key — <strong>shown once</strong>. Copy it now; you won't see it again.</p>
                  <code className="key-value">{revealKeyReveal}</code>
                  <div className="claim-actions">
                    <button className="ghost" autoFocus onClick={copyRevealKey}>Copy &amp; done</button>
                    <button className="ghost" onClick={closeRevealKey}>I saved it</button>
                  </div>
                </div>
              </div>
            )}
          </>
        )}

              </main>
    </div>
  )
}

// #2728: the Configured-packs dialog — the product surface the state model and
// its REST pair landed for (PR #8648). It edits the graph's WHOLE pack set in
// one draft and saves once, because `PUT /v1/graphs/{graph_id}/packs` is a full
// desired-state replace with `expected_revision`: one save is one revision bump
// and one audit record, and "remove" is expressed by OMITTING the namespace
// (the server tombstones it — a `status: 'removed'` input is a 422, so the
// dialog never sends one).
//
// States are distinct by construction, not by copy: loading; load error with a
// reload (and a 404/403 variant whose remedy is closing the dialog, not
// retrying); an explicit EMPTY set (legitimate — configuration pins the graph,
// so "no packs" is preservable and must not be confused with an error); a
// non-admin read-only view (the controls are disabled with the reason stated,
// mirroring — never preceding — the server's 403); and a save error that keeps
// the user's draft intact so a 409 is "reload and retry", not "start over".
function PacksModal(props) {
  const {
    graphId, graphName, status, body, draft, error, notice, saving, addNs,
    canManage, onClose, onReload, onSave, onToggle, onRemove,
    onAddNsChange, onAdd, dialogRef,
  } = props
  if (!graphId) return null
  // Both derivations read the DRAFT, not `body`: the table is the set the save
  // will apply (so Remove/Add are visible the moment they are clicked) and the
  // add-list is diffed against the same set (so a removed pack is offered back
  // without discarding the whole draft). `body` supplies display-only fields.
  const rows = draftRows(body || { packs: [] }, draft)
  const offered = addableFromDraft(body, draft)
  const dirty = body ? draftIsDirty(body, draft) : false
  return (
    <div
      className="modal-backdrop"
      onClick={() => { if (!saving) onClose() }}
    >
      <div
        className="modal packs-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="packs-modal-title"
        ref={dialogRef}
        tabIndex={-1}
        onClick={(e) => e.stopPropagation()}
        onKeyDown={(e) => {
          // #2577: APG modal containment — wrap Tab/Shift+Tab at the dialog
          // boundary. The background is inert too (applyBackgroundInert, held
          // by the App's effect), so focus cannot reach the page behind the
          // backdrop by Tab or by a screen reader's virtual cursor.
          if (e.key === 'Tab') { if (containTabFocus(e.currentTarget, { shiftKey: e.shiftKey })) e.preventDefault() } else if (e.key === 'Escape' && !saving) onClose()
        }}
      >
        <h3 id="packs-modal-title">Configured packs — {graphName}</h3>
        <p className="dim small">
          Which packs this graph draws its vocabulary from. What is already in the graph is never
          deleted — turning a pack off stops new classification into its kinds.
        </p>

        {status === 'loading' && (
          <>
            <p className="dim">Loading packs…</p>
            {/* A state with no dismissable control is a trap: the read may be
                slow (the graph's pack read is O(nodes)), so Close is offered
                while it is in flight — the same control, and the same
                never-mid-save gate, as the ok state's. */}
            <button type="button" className="ghost small" disabled={saving} onClick={onClose}>Close</button>
          </>
        )}

        {status === 'error' && (
          <div className="error" role="alert" style={{ marginTop: '0.5rem' }}>
            {(error && error.message) || 'Couldn\u2019t load this graph\u2019s packs.'}
            <div style={{ marginTop: '0.5rem', display: 'flex', gap: '0.5rem' }}>
              {error && error.kind === 'missing' ? null : (
                <button type="button" className="ghost small" onClick={onReload}>Reload</button>
              )}
              <button type="button" className="ghost small" onClick={onClose}>Close</button>
            </div>
          </div>
        )}

        {status === 'ok' && body && (
          <>
            {body.configured === false && (
              // The back-compat contract made visible — and WHICH one depends on
              // the records, not on the flag (#9691): only a record-less graph
              // resolves to the whole catalog; a starter-seeded one (the hosted
              // default graph) is narrowed to the packs listed below, so it must
              // not be told the full catalog applies. The sentence is selected
              // in packs.js by the resolved-set predicate.
              <p className="dim small" style={{ marginTop: '0.4rem' }}>{unconfiguredConsequence(body)}</p>
            )}
            {rows.length === 0 ? (
              <p className="dim small" style={{ marginTop: '0.4rem' }}>
                No packs configured for this graph — add one below.
              </p>
            ) : (
              <table className="packs-table">
                <thead>
                  <tr>
                    <th>Pack</th><th>Namespace</th><th>Version</th><th>Kinds</th><th>Source</th><th>Status</th><th><span className="sr-only">Actions</span></th>
                  </tr>
                </thead>
                <tbody>
                  {rows.map((r) => {
                    // `r.status` IS the draft's status (draftRows reads the draft,
                    // not the last server read), so a toggle or a removal shows
                    // up on the very next render.
                    const pending = r.status
                    return (
                      <tr key={r.namespace} className={pending === 'disabled' ? 'pack-row-off' : undefined}>
                        <td>{r.name}</td>
                        <td><code>{r.namespace}</code></td>
                        <td>{r.version}</td>
                        <td>{r.kindCountLabel}</td>
                        <td>{r.sourceLabel}</td>
                        <td>
                          <span className={pending === 'active' ? 'live' : 'revoked'}>{pending === 'active' ? 'Active' : 'Off'}</span>
                        </td>
                        <td className="pack-row-actions">
                          <button
                            type="button"
                            className="ghost small"
                            disabled={!canManage || saving}
                            title={pending === 'active' ? PACK_CONSEQUENCE.disable : PACK_CONSEQUENCE.enable}
                            aria-label={`${pending === 'active' ? 'Turn off' : 'Turn on'} ${r.name} for this graph`}
                            onClick={() => onToggle(r.namespace)}
                          >{pending === 'active' ? 'Turn off' : 'Turn on'}</button>{' '}
                          <button
                            type="button"
                            className="ghost small"
                            disabled={!canManage || saving}
                            title={PACK_CONSEQUENCE.remove}
                            aria-label={`Remove ${r.name} from this graph`}
                            onClick={() => onRemove(r.namespace)}
                          >Remove</button>
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            )}

            {/* What each verb does to data the graph already holds. One
                sentence per verb, from packs.js — the same strings the row
                buttons carry as titles, so the copy cannot drift. */}
            <ul className="dim small packs-consequences">
              <li><strong>Turn off</strong> — {PACK_CONSEQUENCE.disable}</li>
              <li><strong>Remove</strong> — {PACK_CONSEQUENCE.remove}</li>
              <li><strong>Add</strong> — {PACK_CONSEQUENCE.add}</li>
            </ul>

            <div className="packs-add">
              <label htmlFor="packs-add-select" className="dim small">Add a pack</label>
              {offered.length === 0 ? (
                <p className="dim small">
                  {/* `catalog_ok: false` is the server saying it could not READ
                      the catalog — an empty add-list then must not claim that
                      everything is already on the graph. */}
                  {addListEmptyLine(body)}
                  {body.catalog_ok === false && (
                    <>{' '}<button type="button" className="ghost small" onClick={onReload}>Reload</button></>
                  )}
                </p>
              ) : (
                <>
                  <select
                    id="packs-add-select"
                    className="graph-recording-select"
                    value={addNs}
                    disabled={!canManage || saving}
                    aria-label="Pack to add to this graph"
                    onChange={(e) => onAddNsChange(e.target.value)}
                  >
                    <option value="">Choose a pack…</option>
                    {offered.map((p) => <option key={p.namespace} value={p.namespace}>{p.label}</option>)}
                  </select>{' '}
                  <button
                    type="button"
                    className="ghost small"
                    disabled={!canManage || saving || !addNs}
                    onClick={onAdd}
                  >Add</button>
                </>
              )}
            </div>

            {notice && (
              <p className="dim small" role="status" aria-live="polite">
                {notice}
                {/* The out-of-band notice tells the user to reload, so the
                    action it names has to be HERE — it otherwise points at a
                    control that only exists in the error states. */}
                {' '}<button type="button" className="ghost small" onClick={onReload}>Reload</button>
              </p>
            )}
            {error && (
              <p className="error" role="alert" style={{ marginTop: '0.5rem' }}>
                {error.message}
                {error.kind === 'conflict' && (
                  <>{' '}<button type="button" className="ghost small" onClick={onReload}>Reload</button></>
                )}
              </p>
            )}

            <div className="new-key-actions" style={{ marginTop: '0.8rem' }}>
              {/* Initial focus lands on Close (always enabled, least
                  destructive) so focus is INSIDE the dialog the moment it
                  opens — autoFocus on Save would no-op whenever the draft is
                  clean, which is every time the dialog opens. */}
              <button type="button" className="ghost" autoFocus disabled={saving} onClick={onClose}>Close</button>
              <button
                type="button"
                className="btn-primary"
                disabled={!canManage || saving || !dirty}
                title={canManage ? undefined : 'Only owners and admins can change a graph\u2019s packs.'}
                onClick={onSave}
              >{saving ? 'Saving…' : 'Save changes'}</button>
            </div>
            {!canManage && (
              <p className="dim small">Read-only — only owners and admins can change a graph’s packs.</p>
            )}
          </>
        )}
      </div>
    </div>
  )
}

// #2784: per-graph "last backup". #3376: the ticker is the ONE shared
// `useNowTick()` clock (module-level; one `setInterval` for the whole app) —
// NOT a per-row interval, and never an App-scope one (App already declares
// `now` for the 1s overview skeleton, and a second interval there would
// re-render the whole dashboard on every backup tick). The label text comes
// only from graphBackupCellState: this component never invents a state claim.
// #3376 (2): the loading `…` now has the shared BACKUP_LOADING_FLOOR_MS
// terminal floor (useLoadingFloor) so a hung list resolves like the
// BackupsCard instead of showing `…` forever. The cell keeps its own
// aria-label AND an sr-only copy of the same explanation, because the tooltip
// is unreachable for keyboard/AT users on a non-focusable cell and the
// visible glyph (`…`/`—`) carries no meaning in a table read-out.
function GraphBackupCell({ g, summary, status, backupsEnabled }) {
  const now = useNowTick()
  const loadingFloorHit = useLoadingFloor(status === 'loading')
  const state = graphBackupCellState(g, summary, status, now, backupsEnabled, loadingFloorHit)
  return (
    <td className="graph-backup" title={state.title} aria-label={state.title}>
      <span
        className={state.kind === 'ok' || state.kind === 'none' ? 'small' : 'dim small'}
        aria-hidden="true"
      >
        {state.label}
      </span>
      <span className="sr-only">{state.title}</span>
    </td>
  )
}

// #1728 Slice 3 (Tasks 16-17): the ONE shared Memory-sources surface — rendered
// on the wizard step-1 AND the dashboard Overview panel (same component, same
// toggle set + state machine). Three toggles (issues / docs / sessions)
// reuse role="switch"/aria-checked; row failures render under the row with
// role="alert" (never the global 402-upgrade banner); status regions carry
// aria-live="polite". #1927: the misled-user re-ask pane (exactly-once gate)
// was removed with the consent gate — sessions are default-ON (ToS-covered)
// and the sessions toggle here is the quiet off-switch.
function MemorySources(props) {
  const {
    state, stateUnavailable = false, loading, wizardHarness, github,
    issuesWantOn, docsWantOn,
    indexJob, docsJob,
    indexBusy = false, docsBusy = false,
    memoryBusy, memoryErrors,
    reposList, reposLoaded, reposLoadFailed, docsScope, issuesScope, branchLists,
    graphs = [],
    onRepoRoutingChange = null,
    onToggleIssues, onToggleDocs, onToggleSessions,
    // #4258: optional — the byte-pinned ARCHIVED wizard block (#2361 rollback)
    // shares this component and must stay untouched, so its call site omits the
    // prop; the LIVE Settings surface always passes it. `null` (not a no-op)
    // so the row is NOT rendered where no handler exists — an inert switch
    // that silently does nothing is worse than an absent one.
    onToggleCaptureExtract = null,
    onToggleAutoInject = null,
    issueAnalysis = null,
    issueAnalysisChoice = null,
    onIssueAnalysisChange = null,
    isOwnerAdmin = false,
    onConnectGithub, onIndexDocs, onReindexGithub,
    onDocsScopeChange, onIssuesScopeChange, onLoadBranches,
    // #3513: the grid's explicit render order (both mounts pass
    // DATA_SOURCES_ORDER) — the wizard renders status + the pointer, and the
    // Settings mount renders the SAME grid, so an existing user sees ONE
    // presentation of the source list. The order is a prop, never the array
    // literal's incidental order (a render-order assertion depends on that).
    order = DATA_SOURCES_ORDER,
    // #3513 §2: which SURFACE is rendering this source list. Epic #1714
    // decision #2 pins the split: the WIZARD mount renders status + the
    // "your agent installs the recorder" pointer, while the SETTINGS mount
    // additionally renders the manual-install recipe as a collapsed
    // disclosure (a Settings-first user never saw the agent prompt, so the
    // recipe would otherwise be orphaned). The default is the WIZARD surface —
    // fail-closed: a mount that does not declare a surface must not publish
    // the manual path. `memorySourcesProps` carries the Settings surface for the
    // Settings mount and the wizard mount overrides it, exactly as
    // `wizardHarness` is handled below.
    //
    // #3514 makes this ONE prop serve TWO readers, which is why it may not have
    // a per-issue default: it still gates the install recipe (#3513 §2), and it
    // is now also the `surface` field of the demand record the click posts
    // (`tortoise/demand.py::DEMAND_PROPS`). The values are the same two
    // (`DEMAND_SURFACE_WIZARD` = 'wizard', `DEMAND_SURFACE_SETTINGS` =
    // 'settings'), and the fail-closed default #3513 §2 chose for the recipe
    // gate is kept here verbatim — an undeclared mount records a click as a
    // wizard click, never as a Settings one it never rendered.
    surface = DEMAND_SURFACE_WIZARD,
    // #3514 / #15900: the request seam the click posts through and the selected
    // Organization. Absent on the ARCHIVED rollback block, so it fails closed
    // (opens the notice, never writes an unpinned record).
    recordDemandClick = null,
    demandOrgId = null,
    demandOrgName = '',
    demandMemberId = '',
    demandSession: sharedDemandSession = null,
    loadDemandHistory = null,
    requestedOpenTile = null,
    requestedOpenSeq = 0,
    onRequestedOpenHandled = null,
  } = props

  // #18083: a Sync button reports busy only for its own sync job (indexBusy /
  // docsBusy or a starting/started job), never for a source toggle PATCH.
  const issuesSyncing = Boolean(indexBusy)
    || Boolean(indexJob && (indexJob.status === 'starting' || indexJob.status === 'started'))
  const docsSyncing = Boolean(docsBusy)
    || Boolean(docsJob && (docsJob.status === 'starting' || docsJob.status === 'started'))

  // #1894: relative-time ticker — keeps "Indexed · 2 min ago" and the job
  // status lines fresh WITHOUT a poll or reload. Declared BEFORE the early
  // returns (hooks rules: loading/state guards return early). #3376: the
  // shared useNowTick() clock (ONE module-level interval for the whole app,
  // also driving the Graphs Last-backup column) replaces the local copy.
  const now = useNowTick()

  // #3513: the grid's own state. Hooks are declared BEFORE the early returns
  // (rules of hooks — the loading/state guards return early below).
  //
  // `openTile` is the one expanded tile's SOURCE id; the recording tile is
  // expanded by default at the SETTINGS mount (the pinned sibling-panel contract;
  // #14907 excludes it from the wizard mount, which decides recording one page
  // earlier — see the paragraph below), so the Sessions control is reachable
  // without a click. A shipped tile opens ONE
  // panel at a time; a coming-soon tile opens the demand dialog instead (its
  // activation is the demand signal, #3514) and no panel.
  // #14907: the wizard mount no longer carries the recording panel, so it must
  // not open on it either (an `openTile` naming a panel that is not rendered is
  // a permanent no-op that would also keep the first tile from expanding).
  const [openTile, setOpenTile] = React.useState(surface === DEMAND_SURFACE_WIZARD ? null : 'sessions')
  const requestedTileKey = requestedOpenTile
  const requestedTileSeq = requestedOpenSeq
  const requestedTileSurface = surface
  const requestedTileReady = !loading && !!state && !stateUnavailable
  const requestedTileUnavailable = !loading && (!state || stateUnavailable)
  const handledRequestedSeqRef = React.useRef(0)
  const onRequestedOpenHandledRef = React.useRef(onRequestedOpenHandled)
  onRequestedOpenHandledRef.current = onRequestedOpenHandled
  React.useEffect(() => {
    if (!requestedTileSeq || !requestedTileKey || requestedTileSurface === DEMAND_SURFACE_WIZARD) return undefined
    if (handledRequestedSeqRef.current === requestedTileSeq) return undefined
    if (requestedTileReady || requestedTileUnavailable) return undefined
    if (typeof document === 'undefined') return undefined
    const cancelIfMovedElsewhere = (ev) => {
      const panel = document.getElementById(`integration-panel-${requestedTileKey}`)
      if (panel && ev?.target && panel.contains(ev.target)) return
      handledRequestedSeqRef.current = requestedTileSeq
      onRequestedOpenHandledRef.current?.(requestedTileSeq)
    }
    document.addEventListener('focusin', cancelIfMovedElsewhere, true)
    document.addEventListener('input', cancelIfMovedElsewhere, true)
    document.addEventListener('change', cancelIfMovedElsewhere, true)
    document.addEventListener('pointerdown', cancelIfMovedElsewhere, true)
    return () => {
      document.removeEventListener('focusin', cancelIfMovedElsewhere, true)
      document.removeEventListener('input', cancelIfMovedElsewhere, true)
      document.removeEventListener('change', cancelIfMovedElsewhere, true)
      document.removeEventListener('pointerdown', cancelIfMovedElsewhere, true)
    }
  }, [requestedTileKey, requestedTileSeq, requestedTileSurface, requestedTileReady, requestedTileUnavailable])
  React.useEffect(() => {
    if (!requestedTileSeq || !requestedTileKey || requestedTileSurface === DEMAND_SURFACE_WIZARD) return
    if (handledRequestedSeqRef.current === requestedTileSeq) return
    if (requestedTileUnavailable) {
      if (typeof document === 'undefined') return
      const unavailableEl = document.getElementById('memory-sources-unavailable-alert')
      if (!unavailableEl) return
      handledRequestedSeqRef.current = requestedTileSeq
      if (typeof unavailableEl.scrollIntoView === 'function') {
        unavailableEl.scrollIntoView({ block: 'nearest' })
      }
      if (typeof unavailableEl.focus === 'function') {
        unavailableEl.focus()
      }
      onRequestedOpenHandledRef.current?.(requestedTileSeq)
      return
    }
    if (openTile !== requestedTileKey) {
      setOpenTile(requestedTileKey)
      return
    }
    if (!requestedTileReady || typeof document === 'undefined') return
    const panel = document.getElementById(`integration-panel-${requestedTileKey}`)
    if (!panel || panel.hidden) return
    handledRequestedSeqRef.current = requestedTileSeq
    if (typeof panel.scrollIntoView === 'function') {
      panel.scrollIntoView({ block: 'nearest' })
    }
    const focusTarget = panel.querySelector('button[role="switch"], button, input') || panel
    if (typeof focusTarget.focus === 'function') {
      focusTarget.focus()
    }
    onRequestedOpenHandledRef.current?.(requestedTileSeq)
  }, [requestedTileKey, requestedTileSeq, requestedTileSurface, requestedTileReady, requestedTileUnavailable, openTile])
  // #16013: shipped GitHub sources (issues / docs) open in a centered modal
  // dialog rather than an inline panel below the fold, while 'sessions' stays
  // inline on Settings so opening/closing a GitHub modal never collapses it.
  const [sourceModal, setSourceModal] = React.useState(null)
  // #16013 review: a hover/focus tooltip is "content on hover or focus", so
  // WCAG 2.1 SC 1.4.13 requires a way to DISMISS it without moving the pointer
  // or focus, and the APG Tooltip Pattern lists Escape as a required keyboard
  // interaction. A pure-CSS `:hover` reveal has no dismiss path at all. The
  // dismiss/rearm state machine — the dismissed tile's key, the hovered tile's
  // key, and the document-level Escape listener — is extracted to
  // `useIntegrationTooltip` (#16045), so the DOM lane can execute it. Holding
  // the dismissed tile's key is what makes Escape work; it clears on the next
  // focus, so re-focusing the tile shows the tooltip again.
  const tooltip = useIntegrationTooltip()
  const sourceModalArmed = !loading && !!state && (sourceModal === 'issues' || sourceModal === 'docs')
  const sourceModalRestoreRef = React.useRef(null)
  const sourceModalDialogRef = React.useRef(null)
  const sourceModalInertRef = React.useRef(null)
  const sourceModalCloseRef = React.useRef(null)
  React.useEffect(() => {
    if (!sourceModalArmed || typeof document === 'undefined') return undefined
    const el = sourceModalDialogRef.current
    if (!el) return undefined
    const release = applyBackgroundInert(el, document)
    sourceModalInertRef.current = release
    if (typeof el.focus === 'function'
      && !(el.contains && el.contains(document.activeElement))) el.focus()
    return () => { sourceModalInertRef.current = null; release() }
  }, [sourceModalArmed])
  const closeSourceModal = () => {
    setSourceModal(null)
    if (sourceModalInertRef.current) sourceModalInertRef.current()
    // #2577: release inert before restoring focus. #17518: the deferred restore
    // is guarded — a frame firing after the user focused another control drops
    // the restore instead of stealing it back to the tile.
    deferRestoreFocus(sourceModalRestoreRef)
  }
  const openSourceModal = (source, trigger) => {
    rememberFocusedTrigger(sourceModalRestoreRef, undefined)
    if (trigger) rememberRestoreTarget(sourceModalRestoreRef, trigger)
    setSourceModal(source)
  }
  React.useEffect(() => {
    if (!sourceModalArmed) return undefined
    function onKeyDown(e) {
      if (e.key === 'Escape') closeSourceModal()
    }
    document.addEventListener('keydown', onKeyDown)
    return () => document.removeEventListener('keydown', onKeyDown)
  }, [sourceModalArmed])
  const [comingSoonKey, setComingSoonKey] = React.useState(null)
  const [comingSoonOrg, setComingSoonOrg] = React.useState(null)
  const [comingSoonExpanded, setComingSoonExpanded] = React.useState(false)
  // #15900: catalog discovery controls are local to the mount (never persisted).
  const [catalogQuery, setCatalogQuery] = React.useState('')
  const [catalogCategory, setCatalogCategory] = React.useState(CATALOG_ALL)
  // #2392: restore focus to the tile that opened the dialog (or the catalog
  // search if the invoker is gone), and close on Escape.
  const comingSoonRestoreRef = React.useRef(null)
  React.useEffect(() => () => {
    cancelDeferredRestore(sourceModalRestoreRef)
    cancelDeferredRestore(comingSoonRestoreRef)
  }, [])
  const catalogSearchRef = React.useRef(null)
  const comingSoonCloseRef = React.useRef(null)
  // #8670 (a11y): APG containment for the coming-soon dialog; release held in
  // a ref so the close path can run it BEFORE the deferred restoreFocus.
  const comingSoonDialogRef = React.useRef(null)
  const comingSoonInertRef = React.useRef(null)
  const comingSoonClosingRef = React.useRef(false)

  // #15900: one-click interest state lives in the session shared by both pickers
  // and is keyed by Organization. The selected Organization comes from the App
  // (fail-closed: absent means no request is sent).
  const demandOrg = typeof demandOrgId === 'string' ? demandOrgId.trim() : ''
  const demandOrgLabel = typeof demandOrgName === 'string' ? demandOrgName.trim() : ''
  const demandMember = typeof demandMemberId === 'string' ? demandMemberId.trim() : ''
  const demandLoaded = !loading && !!state
  const [localDemandSession] = React.useState(createDemandSession)
  const demandSession = sharedDemandSession || localDemandSession
  const [demandVersion, bumpDemandSession] = React.useReducer((n) => n + 1, 0)
  React.useEffect(() => demandSession.subscribe(() => bumpDemandSession()), [demandSession])
  const historyLoaderRef = React.useRef(loadDemandHistory)
  historyLoaderRef.current = loadDemandHistory
  const recordInterestRef = React.useRef(recordDemandClick)
  recordInterestRef.current = recordDemandClick
  const clickedKeysRef = React.useRef(new Set())
  const prevInterestRef = React.useRef({ org: demandOrg, memberId: demandMember, initialized: false, states: {} })
  const latestInterestSnapshotRef = React.useRef(null)
  const [interestAnnouncement, setInterestAnnouncement] = React.useState('')

  // ONE history read per active mount and Organization. A switch clears the
  // dialog immediately and lets the new Organization's state stand alone.
  React.useEffect(() => {
    setComingSoonKey(null)
    setComingSoonOrg(null)
    if (!demandOrg || demandSession.signedOut) return undefined
    const loader = historyLoaderRef.current
    if (typeof loader !== 'function') return undefined
    void refreshDemandHistory({ session: demandSession, orgId: demandOrg, loadDemandHistory: loader })
    return undefined
  }, [demandOrg, demandSession])

  // Another tab/page committing the same member/Organization/tile claim writes
  // only a coordination record. Refresh the read-only server history so this
  // page never asserts a save from local evidence.
  React.useEffect(() => {
    if (typeof window === 'undefined' || typeof window.addEventListener !== 'function') return undefined
    const onStorage = (e) => {
      if (!e || typeof e.key !== 'string' || !e.key.startsWith(DEMAND_ATTEMPT_STORAGE_PREFIX)) return
      demandSession.notify()
      const loader = historyLoaderRef.current
      if (demandOrg && typeof loader === 'function') {
        void refreshDemandHistory({
          session: demandSession, orgId: demandOrg, loadDemandHistory: loader, force: true,
        })
      }
    }
    window.addEventListener('storage', onStorage)
    return () => window.removeEventListener('storage', onStorage)
  }, [demandOrg, demandSession])

  const dialogArmed = !!comingSoonKey && comingSoonOrg === demandOrg
  React.useEffect(() => {
    const snap = latestInterestSnapshotRef.current
    if (!snap) return
    const prev = prevInterestRef.current
    if (!prev.initialized || prev.org !== snap.org || prev.memberId !== snap.memberId) {
      clickedKeysRef.current.clear()
      prevInterestRef.current = { org: snap.org, memberId: snap.memberId, initialized: true, states: { ...snap.states } }
      setInterestAnnouncement('')
      return
    }
    let nextMsg = ''
    const nextPrevStates = { ...snap.states }
    for (const key of [...clickedKeysRef.current]) {
      if (demandInterestPending(demandSession, snap.org, key, snap.memberId)) {
        nextPrevStates[key] = prev.states[key]
        continue
      }
      const nowState = snap.states[key]
      const prevState = prev.states[key]
      if (nowState === prevState) continue
      if (nowState === INTEREST_STATE.RECORDED) {
        const tile = tileByKey(key)
        nextMsg = demandRecordedCopy(tile ? tile.name : key, snap.orgName)
        clickedKeysRef.current.delete(key)
      } else if (nowState === INTEREST_STATE.UNCONFIRMED) {
        const tile = tileByKey(key)
        nextMsg = demandUnconfirmedCopy(tile ? tile.name : key, snap.orgName)
        clickedKeysRef.current.delete(key)
      } else if (nowState === INTEREST_STATE.FORBIDDEN || nowState === INTEREST_STATE.SIGNED_OUT) {
        clickedKeysRef.current.delete(key)
      }
    }
    prevInterestRef.current = { org: snap.org, memberId: snap.memberId, initialized: true, states: nextPrevStates }
    if (nextMsg) setInterestAnnouncement(nextMsg)
  }, [demandOrg, demandOrgLabel, demandMember, demandLoaded, demandVersion])
  React.useEffect(() => {
    if (!dialogArmed || typeof document === 'undefined') return undefined
    const el = comingSoonDialogRef.current
    if (!el) return undefined
    const release = applyBackgroundInert(el, document)
    comingSoonInertRef.current = release
    if (typeof el.focus === 'function'
      && !(el.contains && el.contains(document.activeElement))) el.focus()
    return () => { comingSoonInertRef.current = null; release() }
  }, [dialogArmed])
  const closeComingSoon = () => {
    if (comingSoonClosingRef.current) return
    comingSoonClosingRef.current = true
    setInterestAnnouncement('')
    setComingSoonKey(null)
    setComingSoonOrg(null)
    // #8670: release the inert background BEFORE the restore lands.
    if (comingSoonInertRef.current) comingSoonInertRef.current()
    // #17518: guarded deferred restore — never steals focus moved elsewhere.
    deferRestoreFocus(comingSoonRestoreRef, {
      fallback: () => catalogSearchRef.current?.focus(),
    })
  }
  const openComingSoon = (key, trigger) => {
    comingSoonClosingRef.current = false
    if (prevInterestRef.current.states[key] !== INTEREST_STATE.RECORDED) {
      clickedKeysRef.current.add(key)
      prevInterestRef.current = {
        ...prevInterestRef.current,
        states: { ...prevInterestRef.current.states, [key]: null },
      }
    }
    setInterestAnnouncement('')
    rememberFocusedTrigger(comingSoonRestoreRef, undefined)
    if (trigger) rememberRestoreTarget(comingSoonRestoreRef, trigger)
    setComingSoonKey(key)
    setComingSoonOrg(demandOrg)
    // The notice is immediate; the interest record reconciles in the background.
    void runDemandInterest({
      session: demandSession,
      orgId: demandOrg,
      memberId: demandMember,
      integrationKey: key,
      surface,
      recordDemandClick: recordInterestRef.current,
      loadDemandHistory: historyLoaderRef.current,
    })
  }
  // Escape is bound on the document too: focus can move out of the dialog only
  // if the card itself loses focus, and the close path stays idempotent.
  React.useEffect(() => {
    if (!dialogArmed) return undefined
    function onKeyDown(e) {
      if (e.key === 'Escape') closeComingSoon()
    }
    document.addEventListener('keydown', onKeyDown)
    return () => document.removeEventListener('keydown', onKeyDown)
  }, [dialogArmed])

  // #1843 Slice 2b: derive the issue-analysis settings before the early returns
  // (rules of hooks) and keep a local draft string for the custom-days input so
  // typing does not persist per keystroke; the draft commits on blur/Enter.
  const resolvedIssueAnalysis = issueAnalysis
    ? normalizeIssueAnalysisSettings(issueAnalysis)
    : hydrateIssueAnalysisSettings(state)
  const resolvedIssueAnalysisChoice = issueAnalysisChoice || windowChoiceFor(resolvedIssueAnalysis)
  const [customDaysDraft, setCustomDaysDraft] = React.useState(
    () => String(resolvedIssueAnalysis.windowDays))
  // #17319: per-repo target-graph save state (row while saving + inline error).
  const [repoRoutingBusy, setRepoRoutingBusy] = React.useState('')
  const [repoRoutingError, setRepoRoutingError] = React.useState('')
  // Reset the draft on any settings/team change so an uncommitted draft never
  // survives a switch (including Custom <-> Lifetime remounts with the same days).
  React.useEffect(() => {
    setCustomDaysDraft(String(resolvedIssueAnalysis.windowDays))
  }, [sourceModal, issueAnalysis, issueAnalysisChoice,
    resolvedIssueAnalysis.enabled, resolvedIssueAnalysis.windowMode, resolvedIssueAnalysis.windowDays])

  // Settings the next control action should start from: a valid pending
  // custom-days draft is folded in so clicking another control right after
  // typing never drops the typed value.
  const issueAnalysisWithPendingDraft = () => {
    if (resolvedIssueAnalysisChoice !== ISSUE_ANALYSIS_WINDOW_CHOICES.CUSTOM) return resolvedIssueAnalysis
    const parsed = parseWindowDaysInput(customDaysDraft)
    if (parsed == null) return resolvedIssueAnalysis
    return { ...resolvedIssueAnalysis, windowMode: 'days', windowDays: parsed }
  }
  const commitCustomDaysDraft = (raw) => {
    const parsed = parseWindowDaysInput(raw)
    if (parsed == null) {
      setCustomDaysDraft(String(resolvedIssueAnalysis.windowDays))
      return
    }
    setCustomDaysDraft(String(parsed))
    const next = applyWindowChoice(
      issueAnalysisWithPendingDraft(), ISSUE_ANALYSIS_WINDOW_CHOICES.CUSTOM, parsed)
    // explicitDays: committing the number is a user edit even if it equals the
    // local default, so hydration lets it win over a stored value.
    if (next) onIssueAnalysisChange(next, ISSUE_ANALYSIS_WINDOW_CHOICES.CUSTOM, true)
  }

  if (loading) {
    return <div className="memory-sources"><p className="dim">Loading data sources…</p></div>
  }
  if (!state || stateUnavailable) {
    return (
      <div className="memory-sources">
        <p id="memory-sources-unavailable-alert" tabIndex={-1} className="error" role="alert">Couldn't load data sources — refresh to try again.</p>
      </div>
    )
  }

  const githubConnected = !!state.github_connected
  const sessionsOn = !!state.session_recording
  // #4258: per-org extraction setting — absence reads ON (matches the server's
  // `.get("capture_extract", True)`), so an older stored state is never OFF.
  const extractOn = state.capture_extract !== false
  const autoInjectOn = state.auto_inject !== false
  const docsIndexed = !!state.github_docs_indexed
  // #1924: the Issues/Docs switches control their OWN source via a persisted
  // ENABLE intent (issues_enabled / docs_enabled) that is INDEPENDENT of the
  // GitHub connection. Before this, the Issues switch's off-state WAS the
  // connection (a full disconnect that also killed docs).
  const issuesOn = issuesSourceOn(state, issuesWantOn)
  const docsOn = docsSourceOn(state, docsWantOn)
  // #1894: "Indexed · <relative time>" (honest — no time when the persisted
  // timestamp is absent, e.g. legacy indexed teams). Independent of
  // connectivity: the label is a historical claim about indexing.
  const docsLabel = docsIndexedLabel(state, now)
  const githubLastIndexed = formatRelativeTime(state.github_indexed_at, now)
  // #16014: derive repo-scope modes, runnable gates, and displayed repo count
  // from pure helpers so the header count matches the checklist and deselection
  // never re-selects repos.
  const issuesMode = repoScopeMode(issuesScope)
  const docsMode = repoScopeMode(docsScope)
  const issuesCanRun = canRunScopedIndex(issuesScope)
  const docsCanRun = canRunScopedIndex(docsScope)
  const availableReposCount = displayedReposCount({
    reposLoaded,
    reposLoadFailed,
    reposListLength: reposList.length,
    statusReposCount: github.repos,
  })
  // #17319: per-repo target graph selector (Settings surface only, when the
  // Organization has more than one active bindable graph).
  const repoRoutingMap = (state.github_repo_graph_map
    && typeof state.github_repo_graph_map === 'object'
    && !Array.isArray(state.github_repo_graph_map))
    ? state.github_repo_graph_map : {}
  const repoRoutingOptions = repoRoutingGraphOptions(graphs)
  const repoRoutingVisible = surface !== DEMAND_SURFACE_WIZARD
    && reposList.length > 0
    && repoRoutingEnabled(graphs)
  const handleRepoRoutingChange = async (repo, graphId) => {
    if (typeof onRepoRoutingChange !== 'function' || repoRoutingBusy) return
    setRepoRoutingError('')
    setRepoRoutingBusy(String(repo || ''))
    const next = nextRepoRoutingMap(repoRoutingMap, {
      repo, org: github && github.org, graphId,
    })
    try {
      await onRepoRoutingChange(next)
    } catch (e) {
      setRepoRoutingError((e && e.message) || 'Could not update repository target graph — try again.')
    } finally {
      setRepoRoutingBusy('')
    }
  }

  // #4915: `status` / `lastError` moved into `HarnessStatusCard` with the rows
  // that read them: the derivations are only ever consumed by a row, and keeping
  // them here would have left local bindings that nothing in this component
  // calls. #14907 then deleted the third derivation outright, with the
  // attribution fragment it fed — the row is a state word plus one action now,
  // so there is no binding to move.

  // #3513: the grid's data. The shipped group is ordered by the explicit
  // `order` prop; the coming-soon group is bounded (COMING_SOON_VISIBLE_LIMIT)
  // with the remainder behind "Show more". The four state inputs are the SAME
  // values the switches below render, so a tile's state and its panel cannot
  // disagree.
  const interestStates = {}
  for (const tile of comingSoonTiles()) {
    interestStates[tile.key] = demandInterestState(demandSession, demandOrg, tile.key, demandMember)
  }
  latestInterestSnapshotRef.current = { org: demandOrg, orgName: demandOrgLabel, memberId: demandMember, states: interestStates }
  const interestAccess = demandAccessCopy(demandSession, demandOrg, demandOrgName)
  const historyInfo = demandHistoryStatus(demandSession, demandOrg)
  const tileStatusInputs = { sessionsOn, issuesOn, docsOn, githubConnected, interestStates }
  // ⛔ review cycle 4: the exclusion list is derived ONCE, ABOVE both groups.
  // (It was first written below `shippedGridTiles`, which read it — a temporal
  // dead zone that only the browser lane caught: 1200 unit tests parse this file
  // but none can execute it. Declared first, read by both.)
  const gridExclude = surface === DEMAND_SURFACE_WIZARD ? ['agent_sessions'] : []
  // #14907: the wizard mount does not show the recording tile — recording is
  // decided on the harness step (block 4). Settings keeps it: that page is the
  // only place the choice can be changed later.
  const shippedGridTiles = orderedTiles(order, { exclude: gridExclude })
    .filter((t) => t.state === INTEGRATION_STATE.SHIPPED)
  // ⛔ review cycle 4: the coming-soon group is built HERE, not inside
  // `orderedTiles` — whose coming-soon arm this page filters away immediately
  // (`.filter(SHIPPED)` above). So threading `exclude` through `orderedTiles`
  // alone excluded nothing that RENDERS. The same list goes to both groups.
  const comingSoon = visibleComingSoon({ expanded: comingSoonExpanded, exclude: gridExclude })
  const catalogFilterActive = catalogQuery.trim() !== '' || catalogCategory !== CATALOG_ALL
  const catalogPool = catalogFilterActive
    ? visibleComingSoon({ expanded: true, exclude: gridExclude })
    : comingSoon
  const catalogCategories = catalogCategoriesFor(
    visibleComingSoon({ expanded: true, exclude: gridExclude }).shown,
  )
  const catalogMatches = filterCatalogTiles(catalogPool.shown, {
    query: catalogQuery, category: catalogCategory,
  })
  const catalogHeadVisible = catalogPool.shown.length > 0
  const catalogEmpty = catalogFilterActive && catalogMatches.length === 0
  const CatalogHeading = surface === DEMAND_SURFACE_WIZARD ? 'h2' : 'h4'
  const comingSoonTile = comingSoonKey ? tileByKey(comingSoonKey) : null
  const clearCatalogFilters = () => {
    setCatalogQuery('')
    setCatalogCategory(CATALOG_ALL)
    catalogSearchRef.current?.focus()
  }

  const renderIntegrationTile = (t) => {
    const isComingSoon = t.state === INTEGRATION_STATE.COMING_SOON
    const isSourceModal = !isComingSoon && (t.source === 'issues' || t.source === 'docs')
    const mark = tileMark(t)
    const open = isSourceModal ? sourceModal === t.source : (!isComingSoon && openTile === t.source)
    const tooltipId = t.tooltip ? `integration-tooltip-${t.key}` : undefined
    return (
      <li
        key={t.key}
        className="integration-tile-cell"
        data-tooltip-dismissed={tooltip.dismissedAttr(t.key, !!t.tooltip)}
        onMouseEnter={() => { if (t.tooltip) tooltip.hover(t.key) }}
        // Re-arm on leave: a tooltip is dismissed for THIS hover/focus episode,
        // not forever — WCAG 2.1's "persistent" requirement is that it stays
        // until dismissed or the trigger is no longer hovered/focused.
        onMouseLeave={() => tooltip.leave(t.key)}
      >
        <button
          type="button"
          className={'integration-tile'
            + (isComingSoon ? ' coming-soon' : '')
            + (isComingSoon && interestStates[t.key] === INTEREST_STATE.RECORDED ? ' interest-recorded' : '')
            + (open ? ' active' : '')}
          data-integration-key={t.key}
          data-state={tileStatus(t, tileStatusInputs)}
          aria-label={tileAriaLabel(t, tileStatusInputs)}
          aria-describedby={tooltipId}
          aria-haspopup={isComingSoon || isSourceModal ? 'dialog' : undefined}
          aria-expanded={isComingSoon || isSourceModal ? undefined : open}
          aria-controls={isComingSoon || isSourceModal ? undefined : `integration-panel-${t.source}`}
          onClick={(e) => (isComingSoon
            ? openComingSoon(t.key, e.currentTarget)
            : (isSourceModal ? openSourceModal(t.source, e.currentTarget) : setOpenTile(t.source)))}
          onKeyDown={(e) => {
            // SC 1.4.13 dismissible: Escape hides the tooltip while focus
            // stays on the tile. No `stopPropagation` — the document-level
            // Escape listener belongs to the source modal, and the tile is
            // never focused while that modal is open.
            if (t.tooltip && e.key === 'Escape') tooltip.dismiss(t.key)
          }}
          onFocus={() => tooltip.clear(t.key)}
          onBlur={() => tooltip.clear(t.key)}
        >
          {/* the fixed-size logo slot: a REAL logo when the tile
              declares one (a vendored mark under `public/marks/`, per
              `integrationsGrid.js`), the monogram otherwise — never a broken
              <img>, and never the literal '?' the logo branch used to
              print while discarding the descriptor (review P2). */}
          {mark.kind === 'logo'
            ? <img className="integration-mark" src={mark.src} alt="" aria-hidden="true" />
            : <span className="integration-mark" aria-hidden="true">{mark.text}</span>}
          <span className="integration-tile-body">
            <span className="integration-name-row">
              <span className="integration-name">{t.name}</span>
              {t.tooltip && (
                <span className="integration-info-dot" aria-hidden="true">i</span>
              )}
            </span>
            {/* #14907: the tile SUBTITLE (one-line description) is removed.
                It restated the name in a sentence, made every tile two
                lines tall, and the state badge below carries the only
                thing the user acts on — so the field it rendered is gone
                from `INTEGRATION_TILES` too. ⛔ #14918 review cycle 11:
                that field used to stay on the tile, kept alive by a
                comment claiming "the coming-soon dialog and the demand
                record read it". Neither ever did: the dialog renders
                `comingSoonTile.name` + `COMING_SOON_DIALOG_BODY`, and
                `demandPayload` sends `{integration_key, action,
                surface}`. A field whose only reader was a comment is
                dead weight that reads as live, so it is deleted rather
                than re-justified. */}
            {/* the state badge: "Coming soon" on an unbuilt tile, the
                state-derived action label on a shipped one. NEVER an
                opacity-muted or disabled tile — a faded tile reads as
                disabled and would suppress the click that IS the signal. */}
            <span className="integration-badge">
              {tileActionLabel(t, tileStatusInputs)}
            </span>
          </span>
        </button>
        {/* #16013 review: the tooltip is a SIBLING of the tile button, not a
            descendant. `<button>` has `Children Presentational: true`
            (WAI-ARIA 1.2), so a `role="tooltip"` element nested inside it
            never reaches the accessibility tree; as a sibling the role is
            real, while `aria-describedby` (above) still binds its text to
            the tile. There is deliberately NO `title` attribute: `title`
            is consulted only when no `aria-describedby` exists, so it
            could never be the fallback the first version claimed — it just
            produced a second, native browser tooltip saying the same
            thing. */}
        {t.tooltip && (
          <span id={tooltipId} role="tooltip" className="integration-tooltip">
            {t.tooltip}
          </span>
        )}
      </li>
    )
  }

  return (
    <div className="memory-sources">
      {/* #3513 (epic #1714 R1): the integration TILE GRID is the source list —
          the single presentation in the product (this same component mounts in
          the wizard's Data-sources step AND in Settings). Built on the two
          primitives that already existed: `.plans-grid` (the grid skeleton)
          and `.harness-surface` (the button-tile interaction). Every tile is a
          real <button> in the tab order — not a roving-tabindex composite —
          because these are independent actions, not a data grid. */}
      <ul className="integrations-grid" aria-label="Data sources">
        {shippedGridTiles.map(renderIntegrationTile)}
      </ul>
      {catalogHeadVisible && (
        <div className="integration-catalog-head">
          <CatalogHeading className="integration-catalog-heading">{CATALOG_HEADING}</CatalogHeading>
          <div className="integration-catalog-controls">
            <input
              type="search"
              className="integration-catalog-search"
              ref={catalogSearchRef}
              value={catalogQuery}
              placeholder={CATALOG_SEARCH_LABEL}
              aria-label={CATALOG_SEARCH_LABEL}
              onChange={(e) => setCatalogQuery(e.target.value)}
            />
            <div className="integration-catalog-filters" role="group" aria-label="Filter integrations">
              {catalogCategories.map((entry) => (
                <button
                  key={entry.id}
                  type="button"
                  data-filter={entry.id}
                  className={'ghost small'
                    + (catalogCategory === entry.id ? ' integration-catalog-chip-active' : '')}
                  aria-pressed={catalogCategory === entry.id}
                  onClick={() => setCatalogCategory(entry.id)}
                >
                  {entry.label}
                </button>
              ))}
            </div>
          </div>
          <p className="dim small integration-catalog-status" role="status">
            {catalogAnnouncement({
              query: catalogQuery, category: catalogCategory, shown: catalogMatches.length,
            })}
          </p>
          {catalogEmpty && (
            <button type="button" className="ghost small" onClick={clearCatalogFilters}>
              {CATALOG_CLEAR_FILTERS_LABEL}
            </button>
          )}
        </div>
      )}
      {catalogMatches.length > 0 && (
        <ul className="integrations-catalog-grid" aria-label="Explore integrations">
          {catalogMatches.map(renderIntegrationTile)}
        </ul>
      )}
      <p className="sr-only" role="status" aria-live="polite">
        {!dialogArmed ? interestAnnouncement : ''}
      </p>
      {/* The bound must not hide the demand signal: tiles revealed here are the
          same buttons as the first paint, so their click is identical. The
          control renders ONLY when it reveals something — an inert control is
          worse than an absent one. */}
      {comingSoon.overBound && !catalogFilterActive && (
        <button
          type="button"
          className="ghost small"
          aria-expanded={comingSoonExpanded}
          onClick={() => setComingSoonExpanded((v) => !v)}
        >
          {comingSoonShowMoreLabel({ expanded: comingSoonExpanded, hidden: comingSoon.hidden })}
        </button>
      )}
      {/* #14907: the Organization-wide disclosure lives under the recording switch
          on the harness step — that is where recording is decided now, and a
          sentence about captured sessions above a list of issue/document sources
          described none of them.
          ⛔ #14918 review cycle 18: moving it there made it WIZARD-ONLY, so
          Settings → Memory sources — the surface #14907 itself keeps as "the only
          way to change recording later" — rendered the promise NOWHERE, and the
          three teach-human leaves render it nowhere either (block 4 needs a
          recorder). The paragraph is restored HERE, guarded off the wizard mount
          so there is still exactly one per surface. */}
      {surface !== DEMAND_SURFACE_WIZARD && (
        <p className="dim small integration-disclosure">
          Captured sessions are filed to your Organization&rsquo;s graph. View or delete them any time in
          Knowledge &rarr; Sources &rarr; Captured sessions.
        </p>
      )}

      {/* #16013: GitHub issues & docs configuration opens in a centered,
          APG-contained modal dialog rather than an inline panel below the fold. */}
      {sourceModalArmed && (
        <div
          className="integration-source-modal-backdrop"
          onMouseDown={(e) => { if (e.target === e.currentTarget) closeSourceModal() }}
        >
          <div
            className="integration-source-modal"
            role="dialog"
            aria-modal="true"
            aria-labelledby="integration-source-modal-title"
            ref={sourceModalDialogRef}
            tabIndex={-1}
            onKeyDown={(e) => {
              if (e.key === 'Tab') { if (containTabFocus(e.currentTarget, { shiftKey: e.shiftKey })) e.preventDefault() }
              else if (e.key === 'Escape') { e.stopPropagation(); closeSourceModal() }
            }}
          >
            <div className="integration-source-modal-head">
              <h3 id="integration-source-modal-title">
                {sourceModal === 'issues' ? 'GitHub Issues' : 'GitHub Docs'}
              </h3>
              <button
                type="button"
                className="ghost small"
                ref={sourceModalCloseRef}
                aria-label="Close"
                onClick={closeSourceModal}
              >
                Close
              </button>
            </div>
            {/* ── Issues toggle ── */}
            <div className="toggle-row integration-panel" id="integration-panel-issues" hidden={sourceModal !== 'issues'}>
        <button
          type="button"
          className="switch"
          role="switch"
          aria-checked={issuesOn}
          data-on={issuesOn ? 'true' : 'false'}
          aria-label="GitHub Issues as a data source"
          onClick={() => onToggleIssues(!issuesOn)}
          disabled={memoryBusy === 'issues'}
          aria-busy={memoryBusy === 'issues'}
        />
        <div className="toggle-body">
          <h4>GitHub Issues</h4>
          <p>Syncs issues, pull requests, and status history from your repositories as work-item Objects and lifecycle Events. Optionally analyzes issue content into your business map using shared Ingest tokens.</p>
          {memoryBusy === 'issues' && <p className="dim small"><InlineSpinner /></p>}
          {onIssueAnalysisChange && (
            <div className="issue-analysis-settings">
              <div className="issue-analysis-toggle">
                <button
                  type="button"
                  className="switch"
                  role="switch"
                  aria-checked={resolvedIssueAnalysis.enabled}
                  data-on={resolvedIssueAnalysis.enabled ? 'true' : 'false'}
                  aria-label="Analyze issues into business map"
                  onClick={() => onIssueAnalysisChange(
                    { ...issueAnalysisWithPendingDraft(), enabled: !resolvedIssueAnalysis.enabled },
                    resolvedIssueAnalysisChoice,
                  )}
                />
                <div className="toggle-body">
                  <h4>
                    Analyze issues into business map{' '}
                    <span className="dim small">{resolvedIssueAnalysis.enabled ? 'On' : 'Off'}</span>
                  </h4>
                  <p>
                    Extracts entities, decisions, outcomes, and relationships from issue content
                    using your organization&rsquo;s shared Ingest tokens. When off, GitHub sync still
                    records work-item Objects and lifecycle Events at zero token cost.
                  </p>
                </div>
              </div>
              {resolvedIssueAnalysis.enabled && (
                <fieldset className="scope-fieldset issue-analysis-window">
                  <legend className="dim small">Lookback window</legend>
                  <div className="scope-mode-row" role="radiogroup" aria-label="Issue analysis lookback window">
                    <label className="scope-option">
                      <input
                        type="radio"
                        name="issues-analysis-window"
                        checked={resolvedIssueAnalysisChoice === ISSUE_ANALYSIS_WINDOW_CHOICES.DAYS_90}
                        onChange={() => onIssueAnalysisChange(
                          applyWindowChoice(issueAnalysisWithPendingDraft(), ISSUE_ANALYSIS_WINDOW_CHOICES.DAYS_90),
                          ISSUE_ANALYSIS_WINDOW_CHOICES.DAYS_90,
                        )}
                      />
                      Last 90 days (default)
                    </label>
                    <label className="scope-option">
                      <input
                        type="radio"
                        name="issues-analysis-window"
                        checked={resolvedIssueAnalysisChoice === ISSUE_ANALYSIS_WINDOW_CHOICES.CUSTOM}
                        onChange={() => {
                          const pending = issueAnalysisWithPendingDraft()
                          const next = applyWindowChoice(
                            pending,
                            ISSUE_ANALYSIS_WINDOW_CHOICES.CUSTOM,
                            pending.windowDays,
                          )
                          if (next) onIssueAnalysisChange(next, ISSUE_ANALYSIS_WINDOW_CHOICES.CUSTOM)
                        }}
                      />
                      Custom days
                    </label>
                    <label className="scope-option">
                      <input
                        type="radio"
                        name="issues-analysis-window"
                        checked={resolvedIssueAnalysisChoice === ISSUE_ANALYSIS_WINDOW_CHOICES.LIFETIME}
                        onChange={() => onIssueAnalysisChange(
                          applyWindowChoice(issueAnalysisWithPendingDraft(), ISSUE_ANALYSIS_WINDOW_CHOICES.LIFETIME),
                          ISSUE_ANALYSIS_WINDOW_CHOICES.LIFETIME,
                        )}
                      />
                      Lifetime
                    </label>
                  </div>
                  {resolvedIssueAnalysisChoice === ISSUE_ANALYSIS_WINDOW_CHOICES.CUSTOM && (
                    <label className="scope-option issue-analysis-days">
                      <input
                        type="number"
                        min={ISSUE_ANALYSIS_MIN_WINDOW_DAYS}
                        max={ISSUE_ANALYSIS_MAX_WINDOW_DAYS}
                        step={1}
                        aria-label="Custom lookback days"
                        value={customDaysDraft}
                        onChange={(e) => setCustomDaysDraft(e.target.value)}
                        onBlur={() => commitCustomDaysDraft(customDaysDraft)}
                        onKeyDown={(e) => {
                          if (e.key === 'Enter') {
                            e.preventDefault()
                            e.currentTarget.blur()
                          }
                        }}
                      />
                      <span className="dim small">days (1–3650)</span>
                    </label>
                  )}
                  <p className="dim small">
                    Bots, chores, and unchanged issues are skipped automatically. Lifetime backfills
                    consume more shared Ingest tokens.
                  </p>
                </fieldset>
              )}
              {memoryErrors.analysis && <p className="error" role="alert">{memoryErrors.analysis}</p>}
            </div>
          )}
          {issuesOn && githubConnected ? (
            <>
              <p className="dim small" aria-live="polite">
                {availableReposCount != null ? `Connected (${availableReposCount} ${availableReposCount === 1 ? 'repo' : 'repos'} available). ` : 'Connected. '}
                {githubLastIndexed ? `Last synced ${githubLastIndexed}. ` : ''}
                <button type="button" className="small" onClick={onReindexGithub} disabled={!issuesCanRun || memoryBusy === 'issues' || issuesSyncing} aria-busy={issuesSyncing}>
                  {issuesSyncing && <InlineSpinner />}
                  {issuesSyncing ? 'Syncing…' : 'Sync now'}
                </button>
              </p>
              {/* #1845 / #16014: repo-scope selector (explicit All repos vs
                  Select specific repos mode — switching to specific repos starts
                  empty instead of re-selecting all repos, and unchecking every
                  repo stays honest instead of snapping back to All repos). */}
              {!(indexJob && (indexJob.status === 'starting' || indexJob.status === 'started')) && (
                <div className="scope-selector">
                  <fieldset className="scope-fieldset">
                    <legend className="dim small">Repos to sync</legend>
                    <div className="scope-mode-row" role="radiogroup" aria-label="GitHub Issues repository scope">
                      <label className="scope-option">
                        <input
                          type="radio"
                          name="issues-repo-scope-mode"
                          checked={issuesMode === REPO_SCOPE_ALL}
                          onChange={() => onIssuesScopeChange({ repos: [] })}
                        />
                        All repos{reposLoaded && reposList.length > 0 ? ` (${reposList.length})` : ''}
                      </label>
                      <label className="scope-option">
                        <input
                          type="radio"
                          name="issues-repo-scope-mode"
                          checked={issuesMode === REPO_SCOPE_SELECTED}
                          onChange={() => onIssuesScopeChange({ repos: issuesScope.repos, mode: REPO_SCOPE_SELECTED })}
                        />
                        Select specific repos
                      </label>
                    </div>
                    {issuesMode === REPO_SCOPE_SELECTED && reposList.length > 0 && (
                      <>
                        <div className="scope-list-actions">
                          <button type="button" className="ghost small" onClick={() => {
                            onIssuesScopeChange({ repos: [...reposList], mode: REPO_SCOPE_SELECTED })
                          }}>
                            Select all
                          </button>
                          <button type="button" className="ghost small" onClick={() => {
                            onIssuesScopeChange({ repos: [], mode: REPO_SCOPE_SELECTED })
                          }}>
                            Clear
                          </button>
                        </div>
                        <div className="scope-repo-list">
                          {reposList.map((r) => (
                            <label key={r} className="scope-option">
                              <input
                                type="checkbox"
                                checked={issuesScope.repos.includes(r)}
                                onChange={(e) => {
                                  const next = toggleScopeRepo(issuesScope.repos, r, e.target.checked)
                                  onIssuesScopeChange({ repos: next, mode: REPO_SCOPE_SELECTED })
                                }}
                              />
                              {r}
                            </label>
                          ))}
                        </div>
                      </>
                    )}
                    {reposLoaded && reposList.length === 0 && (
                      reposLoadFailed
                        ? <span className="dim small">Couldn't load your repository list. Check your GitHub connection and try again.</span>
                        : <span className="dim small">No repositories listed yet. Syncing will cover all accessible repositories.</span>
                    )}
                  </fieldset>
                  <span className="dim small" aria-live="polite">
                    {repoScopeSummary({
                      mode: issuesMode,
                      selectedCount: issuesScope.repos.length,
                      totalCount: reposList.length,
                      reposLoaded,
                    })}
                  </span>
                </div>
              )}
              {repoRoutingVisible && (
                <div className="scope-selector repo-routing-selector">
                  <fieldset className="scope-fieldset">
                    <legend className="dim small">Target graph per repo</legend>
                    <p className="dim small" style={{ marginTop: 0 }}>
                      Route each repository&apos;s issues into a specific graph. Leave a repository on Default graph to use this Organization&apos;s default graph.
                    </p>
                    <div className="scope-repo-list">
                      {reposList.map((r) => {
                        const current = repoRoutingTargetForShort(repoRoutingMap, r, github && github.org)
                        const selectValue = repoRoutingOptions.some((g) => g.id === current) ? current : ''
                        return (
                          <label key={r} className="scope-repo-row">
                            <span>{r}</span>
                            <span className="scope-branch">
                              <span className="dim small">graph</span>
                              <select
                                aria-label={`Target graph for ${r}`}
                                value={selectValue}
                                disabled={!!repoRoutingBusy || typeof onRepoRoutingChange !== 'function'}
                                onChange={(e) => handleRepoRoutingChange(r, e.target.value)}
                              >
                                <option value="">Default graph</option>
                                {repoRoutingOptions.map((g) => (
                                  <option key={g.id} value={g.id}>{g.name || g.id}</option>
                                ))}
                              </select>
                            </span>
                          </label>
                        )
                      })}
                    </div>
                  </fieldset>
                  <span className="dim small" aria-live="polite" aria-busy={!!repoRoutingBusy}>
                    {repoRoutingBusy && <InlineSpinner />}
                    {repoRoutingBusy ? 'Saving target graph…' : ''}
                  </span>
                  {repoRoutingError && <p className="error" role="alert">{repoRoutingError}</p>}
                </div>
              )}
            </>
          ) : issuesWantOn ? (
            <p className="dim small">
              <button type="button" className="small" onClick={onConnectGithub} disabled={github.busy} aria-busy={github.busy}>
                {github.busy && <InlineSpinner />}
                {github.busy ? 'Connecting…' : 'Connect GitHub'}
              </button>{' '}
              to sync issues and pull requests.
            </p>
          ) : githubConnected ? (
            // #1924: Issues off is NOT a GitHub disconnect — say so, so the
            // off state never reads as "your connection was torn down".
            <p className="dim small">GitHub Issues is paused. Your GitHub connection stays active for GitHub Docs, and you can turn issues back on anytime.</p>
          ) : null}
          {issuesOn && indexJob && <GithubIndexStatus job={indexJob} now={now} />}
          {memoryErrors.issues && <p className="error" role="alert">{memoryErrors.issues}</p>}
        </div>
      </div>

      {/* ── Docs toggle ── */}
      <div className="toggle-row integration-panel" id="integration-panel-docs" hidden={sourceModal !== 'docs'}>
        <button
          type="button"
          className="switch"
          role="switch"
          aria-checked={docsOn}
          data-on={docsOn ? 'true' : 'false'}
          aria-label="GitHub Docs as a data source"
          onClick={() => onToggleDocs(!docsOn)}
          disabled={memoryBusy === 'docs'}  // #1924: NOT terminal once indexed — docs can be turned off independently of the GitHub connection (and of issues)
          aria-busy={memoryBusy === 'docs'}
        />
        <div className="toggle-body">
          <h4>GitHub Docs</h4>
          <p>Syncs markdown files from your repositories' docs/ folders.</p>
          {memoryBusy === 'docs' && <p className="dim small"><InlineSpinner /></p>}
          {!githubConnected && !docsIndexed && docsWantOn ? (
            <p className="dim small">
              <button type="button" className="small" onClick={onConnectGithub} disabled={github.busy} aria-busy={github.busy}>
                {github.busy && <InlineSpinner />}
                {github.busy ? 'Connecting…' : 'Connect GitHub'}
              </button>{' '}
              to sync docs from your repositories.
            </p>
          ) : !githubConnected && !docsIndexed ? (
            <p className="dim small">Connect GitHub first to sync docs.</p>
          ) : null}
          {docsOn && docsIndexed && docsLabel && (
            <p className="memory-source-state" aria-live="polite">{docsLabel}</p>
          )}
          {githubConnected && !docsOn && docsIndexed && (
            // #1924: docs off is a source choice, not a disconnect or a delete.
            <p className="dim small">GitHub Docs is paused. Previously synced docs stay in your Organization, and you can turn syncing back on anytime.</p>
          )}
          {githubConnected && docsOn && !docsJob && (
            <>
              {/* #1845 / #16014: repo + branch scope for the docs index — explicit
                  All repos vs Select specific repos mode; when specific repos are
                  picked, each gets its own branch picker. */}
              <div className="scope-selector">
                <fieldset className="scope-fieldset">
                  <legend className="dim small">Repos to sync</legend>
                  <div className="scope-mode-row" role="radiogroup" aria-label="GitHub Docs repository scope">
                    <label className="scope-option">
                      <input
                        type="radio"
                        name="docs-repo-scope-mode"
                        checked={docsMode === REPO_SCOPE_ALL}
                        onChange={() => onDocsScopeChange({ ...docsScope, repos: [], mode: REPO_SCOPE_ALL })}
                      />
                      All repos{reposLoaded && reposList.length > 0 ? ` (${reposList.length})` : ''}
                    </label>
                    <label className="scope-option">
                      <input
                        type="radio"
                        name="docs-repo-scope-mode"
                        checked={docsMode === REPO_SCOPE_SELECTED}
                        onChange={() => onDocsScopeChange({ ...docsScope, mode: REPO_SCOPE_SELECTED })}
                      />
                      Select specific repos
                    </label>
                  </div>
                  {docsMode === REPO_SCOPE_SELECTED && reposList.length > 0 && (
                    <>
                      <div className="scope-list-actions">
                        <button type="button" className="ghost small" onClick={() => {
                          onDocsScopeChange({ ...docsScope, repos: [...reposList], mode: REPO_SCOPE_SELECTED })
                          if (reposList.length <= 10) reposList.forEach((r) => onLoadBranches(r))
                        }}>
                          Select all
                        </button>
                        <button type="button" className="ghost small" onClick={() => {
                          onDocsScopeChange({ ...docsScope, repos: [], mode: REPO_SCOPE_SELECTED })
                        }}>
                          Clear
                        </button>
                      </div>
                      <div className="scope-repo-list">
                        {reposList.map((r) => {
                          const checked = docsScope.repos.includes(r)
                          const repoInfo = Object.prototype.hasOwnProperty.call(branchLists, r)
                            ? branchLists[r] || { branches: [], defaultBranch: '' }
                            : { branches: [], defaultBranch: '' }
                          const branches = repoInfo.branches || []
                          const defaultBranch = repoInfo.defaultBranch || ''
                          const currentBranch = docsScope.branches[r] || ''
                          return (
                            <div key={r} className="scope-repo-row">
                              <label className="scope-option">
                                <input
                                  type="checkbox"
                                  checked={checked}
                                  onChange={(e) => {
                                    const next = toggleScopeRepo(docsScope.repos, r, e.target.checked)
                                    onDocsScopeChange({ ...docsScope, repos: next, mode: REPO_SCOPE_SELECTED })
                                    if (e.target.checked) onLoadBranches(r)
                                  }}
                                />
                                {r}
                              </label>
                              {checked && (
                                <label className="scope-branch">
                                  <span className="dim small">branch</span>
                                  <select
                                    value={currentBranch}
                                    onFocus={() => onLoadBranches(r)}
                                    onChange={(e) => onDocsScopeChange({
                                      ...docsScope,
                                      branches: { ...docsScope.branches, [r]: e.target.value },
                                    })}
                                  >
                                    {/* review P2-4: the default option carries the
                                        repo's API default branch ('' falls back to
                                        main/master server-side); the seeding effect
                                        sets branches[r] to that same value so the
                                        select matches. */}
                                    <option value={defaultBranch || ''}>default ({defaultBranch || 'main'})</option>
                                    <option value="all">all branches</option>
                                    {branches.filter((b) => b !== defaultBranch && b !== '' && b !== 'all').map((b) => (
                                      <option key={b} value={b}>{b}</option>
                                    ))}
                                  </select>
                                </label>
                              )}
                            </div>
                          )
                        })}
                      </div>
                    </>
                  )}
                  {reposLoaded && reposList.length === 0 && (
                    reposLoadFailed
                      ? <span className="dim small">Couldn't load your repository list. Check your GitHub connection and try again.</span>
                      : <span className="dim small">No repositories listed yet. Syncing will cover all accessible repositories.</span>
                  )}
                </fieldset>
                <span className="dim small" aria-live="polite">
                  {repoScopeSummary({
                    mode: docsMode,
                    selectedCount: docsScope.repos.length,
                    totalCount: reposList.length,
                    reposLoaded,
                  })}
                </span>
              </div>
              {/* #16013 review: this sentence replaced an INVITATION ("scope the
                  index to the repos you choose") with an absolute claim, and the
                  absolute is false in the DEFAULT scope — the summary one line
                  above reads "Syncing all N repos." under `All repos`, so the
                  same viewport contradicted itself on a privacy question. State
                  the mechanism, which is true in both modes. */}
              <p className="dim small">With All repos selected, everything you can access is synced. Pick specific repositories to narrow it down.</p>
              <p className="dim small">
                <button type="button" className="small" onClick={onIndexDocs} disabled={!docsCanRun || memoryBusy === 'docs' || docsSyncing} aria-busy={docsSyncing}>
                  {docsSyncing && <InlineSpinner />}
                  {docsSyncing ? 'Syncing…' : docsIndexed ? 'Sync docs now' : 'Sync docs'}
                </button>{' '}
                {docsIndexed ? 'to refresh your synced docs.' : 'to bring docs from your repositories into your Organization.'}
              </p>
            </>
          )}
          {docsOn && docsJob && <DocsIndexStatus job={docsJob} now={now} />}
          {memoryErrors.docs && <p className="error" role="alert">{memoryErrors.docs}</p>}
        </div>
      </div>
            <div className="wizard-actions" style={{ marginTop: '0.75rem' }}>
              <button type="button" className="btn-primary" onClick={closeSourceModal}>Done</button>
            </div>
          </div>
        </div>
      )}

      {/* ── Sessions toggle (off-switch; default ON per ToS — per-harness status) ──
          #14907: SETTINGS ONLY. The wizard's data-sources step no longer renders
          it — recording is decided on the harness step (block 4) — and the seven
          per-harness rows were a DEAD list there (plain <div>s with no handler)
          sitting under a page about issue/document sources. One presentation of
          recording, on the page that owns it. */}
      {surface !== DEMAND_SURFACE_WIZARD && (<>
      <div className="toggle-row integration-panel" id="integration-panel-sessions" hidden={openTile !== 'sessions'}>
        <button
          type="button"
          className="switch"
          role="switch"
          aria-checked={sessionsOn}
          data-on={sessionsOn ? 'true' : 'false'}
          aria-label="Agent session recording"
          onClick={() => onToggleSessions(!sessionsOn)}
          disabled={memoryBusy === 'sessions'}
          aria-busy={memoryBusy === 'sessions'}
        />
        <div className="toggle-body">
          {memoryBusy === 'sessions' && <p className="dim small"><InlineSpinner /></p>}
          <h4>Agent session recording</h4>
          <p>
            When on, future sessions from machines that opted in (via <code>{CAPTURE_OPT_IN_LINE}</code> on the hook harnesses, or by installing the capture extension or plugin on Pi or Hermes) are filed to your Organization's
            graph as memory sources. Past chats are not imported automatically{onToggleCaptureExtract
              ? '; whether they are also extracted into memory is controlled below.'
              : '.'}
          </p>
          {memoryErrors.sessions && <p className="error" role="alert">{memoryErrors.sessions}</p>}
          {/* #4915: the rows live in their own module so the DOM lane can
              render them. #14907 stage 4 rewrote WHAT they render: each row is
              a plain state word (`Recording` / `No sessions yet` / `Off`) plus
              the one real action — a sentence the user hands to the agent,
              carrying `tortoise record on|off --harness <h>` — instead of a
              status pill with an attribution fragment. The user never types a
              command; Copy carries it. `surface` still gates the collapsed
              manual-install disclosure (epic #1714 decision #2), which is why
              the prop is forwarded. See `harnessStatusCard.jsx`. */}
          <HarnessStatusCard state={state} surface={surface} />
        </div>
      </div>

      {/* ── Extraction toggle (#4258) — when recording is on, decide whether a
          captured session is ALSO extracted into memory points (default ON;
          #3892 owner ruling 5723832861, reaffirmed by 5737715963). Off = store
          the turns, skip extraction. Rendered only where a handler exists —
          the archived wizard passes none, so an inert switch is not shown. ── */}
      {onToggleCaptureExtract && (
      <div className="toggle-row integration-panel" hidden={openTile !== 'sessions'}>
        <button
          type="button"
          className="switch"
          role="switch"
          aria-checked={extractOn}
          data-on={extractOn ? 'true' : 'false'}
          aria-label="Extract sessions into memory"
          onClick={() => onToggleCaptureExtract(!extractOn)}
          disabled={!!memoryBusy || !sessionsOn}
          aria-busy={memoryBusy === 'extract'}
        />
        <div className="toggle-body">
          {memoryBusy === 'extract' && <p className="dim small"><InlineSpinner /></p>}
          <h4>Extract sessions into memory</h4>
          <p>
            When on, each session captured through this service is also
            extracted into memories once a provider key is configured. When
            off, those sessions are stored only — their turns stay searchable,
            but nothing is extracted, and captures made through this service
            while this is off stay unextracted until extraction is turned back
            on and they are captured again.
          </p>
          {!sessionsOn && (
            <p className="dim small">Turn on agent session recording to change this.</p>
          )}
          {memoryErrors.extract && <p className="error" role="alert">{memoryErrors.extract}</p>}
        </div>
      </div>
      )}
      {/* ── End extraction toggle (#4258) ── */}

      {/* ── Automatic memory injection ceiling (#15816) — Organization default
          (default ON). Turning this OFF enforces a hard ceiling across EVERY
          graph in the Organization (Org-OFF overrides Graph-ON). Always visible
          on Settings → Memory sources and independent of session recording. ── */}
      {onToggleAutoInject && (
      <div className="toggle-row integration-panel" id="org-auto-inject-row">
        <button
          type="button"
          className="switch"
          role="switch"
          aria-checked={autoInjectOn}
          data-on={autoInjectOn ? 'true' : 'false'}
          aria-label="Automatic memory injection"
          onClick={() => onToggleAutoInject(!autoInjectOn)}
          disabled={!!memoryBusy || !isOwnerAdmin}
          aria-busy={memoryBusy === 'auto_inject'}
        />
        <div className="toggle-body">
          {memoryBusy === 'auto_inject' && <p className="dim small"><InlineSpinner /></p>}
          <h4>Automatic memory injection</h4>
          <p>
            When on, connected agents automatically inject relevant Tortoise
            memories at session start and on matching prompts (configurable per
            harness locally via <code>tortoise inject</code>, and per graph in
            the Graphs tab). When off, automatic injection is disabled across
            every graph in this Organization — manual CLI/API reads and MCP
            tools stay available.
          </p>
          {!isOwnerAdmin && (
            <p className="dim small">Only owners and admins can change this Organization policy.</p>
          )}
          {memoryErrors.auto_inject && <p className="error" role="alert">{memoryErrors.auto_inject}</p>}
        </div>
      </div>
      )}
      </>)}

      {/* #15900 owner decision: an intentional click on an unavailable tile
          immediately opens this "Coming soon" notice; Close is the only action.
          The interest record reconciles in the background and updates the
          tile's own state — this dialog never asks the person to manage a
          technical retry or promises a delivery date. */}
      {comingSoonTile && comingSoonOrg === demandOrg && (
        <div
          className="integration-modal-backdrop"
          onMouseDown={(e) => { if (e.target === e.currentTarget) closeComingSoon() }}
        >
          <div
            className="integration-modal"
            role="dialog"
            aria-modal="true"
            aria-labelledby="integration-modal-title"
            aria-describedby="integration-modal-body integration-access-status"
            aria-busy={demandInterestPending(demandSession, demandOrg, comingSoonTile.key, demandMember)}
            ref={comingSoonDialogRef}
            tabIndex={-1}
            onKeyDown={(e) => {
              if (e.key === 'Tab') { if (containTabFocus(e.currentTarget, { shiftKey: e.shiftKey })) e.preventDefault() }
              else if (e.key === 'Escape') closeComingSoon()
            }}
          >
            <h3 id="integration-modal-title">{COMING_SOON_DIALOG_TITLE}</h3>
            <p id="integration-modal-body">
              <strong>{comingSoonTile.name}</strong>
              {!interestAccess && demandOrg && demandOrgName ? ` · ${demandOrgName}` : ''}
              <br />{COMING_SOON_DIALOG_BODY}
            </p>
            <div id="integration-access-status" role="status" aria-live="polite">
              {interestAccess && <p className="error small">{interestAccess}</p>}
              {!interestAccess && historyInfo.partial
                && interestStates[comingSoonTile.key] !== INTEREST_STATE.RECORDED && (
                  <p className="dim small">{DEMAND_HISTORY_PARTIAL_COPY}</p>
              )}
              {interestAnnouncement && <span className="sr-only">{interestAnnouncement}</span>}
            </div>
            <div className="wizard-actions">
              <button
                type="button"
                className="btn-primary"
                autoFocus
                ref={comingSoonCloseRef}
                onClick={closeComingSoon}
              >
                Close
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}

// #1728 (Task 16/17): github index-job status line — terminal states pinned:
// "indexing complete (N issues)" success + "indexing failed — retry"
// (exhausted); eviction-expired = "status expired — re-check" (never a retry
// loop); aria-live on the region.
function GithubIndexStatus({ job, now }) {
  if (!job) return null
  if (job.status === 'starting' || job.status === 'started') {
    // review P2-10: 'starting' is the pre-POST state (job id not yet known) —
    // render the same in-progress line so the ~2s gap isn't silent.
    // #1894: live progress line (elapsed + repos + ETA from REAL signal —
    // ETA suppressed until progress > 0, never fabricated).
    const line = jobStatusLine(job, now)
    const analysis = jobAnalysisSummary(job)
    const base = line ? `Syncing… · ${line}` : 'Syncing in progress…'
    return <p className="dim small" role="status" aria-live="polite"><InlineSpinner />{analysis.length ? `${base} · ${analysis.join(' · ')}` : base}</p>
  }
  if (job.status === 'completed') {
    const repos = job.repos_processed != null ? ` across ${job.repos_processed} repos` : ''
    const beyond = job.issues_beyond_window ? `; ${job.issues_beyond_window} issues beyond window` : ''
    const quota = job.quota_hit ? ' (plan quota reached — sync more later)' : ''
    const analysis = jobAnalysisSummary(job)
    const analysisLine = analysis.length ? ` ${analysis.join(' · ')}.` : ''
    return <p className="dim small" aria-live="polite">Sync complete{repos}{beyond}{quota}.{analysisLine}</p>
  }
  if (job.status === 'failed') {
    return <p className="error small" role="alert">Sync failed — {job.error || 'retry'}</p>
  }
  if (job.status === 'expired') {
    return <p className="dim small" aria-live="polite">Status expired — re-check</p>
  }
  if (job.status === 'timeout') {
    return <p className="dim small" aria-live="polite">Still running — check back in a moment</p>
  }
  return null
}

// #1728 (Task 16/17): docs-job status line — terminal states distinct: "N
// documents indexed" success / failed-with-reason (in-flight | base-unset |
// exhausted — distinct copy, never a retry loop) / "status expired — re-check".
function DocsIndexStatus({ job, now }) {
  if (!job) return null
  if (job.status === 'starting' || job.status === 'started') {
    // review P2-10: 'starting' is the pre-POST state — same in-progress line.
    // #1894: live progress line (elapsed + repos + ETA).
    const line = jobStatusLine(job, now)
    return <p className="dim small" role="status" aria-live="polite"><InlineSpinner />{line ? `Docs syncing… · ${line}` : 'Syncing docs in progress…'}</p>
  }
  if (job.status === 'completed') {
    const quota = job.quota_hit ? ' (plan quota reached)' : ''
    const repos = job.repos_processed != null ? ` across ${job.repos_processed} repos` : ''
    return <p className="dim small" aria-live="polite">{job.documents_indexed ?? 0} documents indexed{repos}{quota}.</p>
  }
  if (job.status === 'failed') {
    const err = job.error || ''
    const reason = /TORTOISE_INGEST_BASE_DIR|base dir|base is not set/i.test(err)
      ? 'docs sandbox not configured'
      : /quota|exhaust/i.test(err)
        ? 'plan quota reached'
        : /in[- ]flight|already running/i.test(err)
          ? 'a docs job is already running'
          : 'retry'
    return <p className="error small" role="alert">Docs sync failed — {reason}</p>
  }
  if (job.status === 'expired') {
    return <p className="dim small" aria-live="polite">Status expired — re-check</p>
  }
  if (job.status === 'timeout') {
    return <p className="dim small" aria-live="polite">Still running — check back in a moment</p>
  }
  return null
}

export { App, MemorySources }

if (typeof document !== 'undefined' && document.getElementById('root')) {
  createRoot(document.getElementById('root')).render(<App />)
}
