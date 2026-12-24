#!/usr/bin/env bash
# Per-team knowledge-graph backup driver (#596) — the app-down/crash-loop leg.
#
# Pre-flight classification is the critical piece: an OOM crash-loop (#545)
# answers /status between restarts, so the driver's DIRECT R2 freshness check
# (aws CLI) is the only signal that covers the app-down case. The direct-R2
# leg runs BEFORE the APP_DOWN early-exit (review P2-2) — it is genuinely
# app-independent.
#   1. aws preflight (R2_DOWN on failure — the REACHABILITY tier, #3147) +
#      DIRECT R2 freshness (per-team,
#      POOLED into ONE subject-less POOL_STALE incident naming the N stale
#      tenants — #4994: one systemic fault is one issue, not one per tenant;
#      per-tenant STALE stays watcher-owned). #14981: the accounting is scoped
#      to the DR-COVERED pool (the sweep's eligible set, read from `per_team:
#      not_eligible`) — every prefix is still measured, and every NON-FRESH one
#      logged, but a pool the sweep will never write again is not a DR failure.
#      Fail-open: no eligibility label ⇒ assert the WHOLE pool, as before.
#      #15104: a SECOND excluded population, for a different reason — a prefix
#      whose org has no row in the control-plane census at all reads `per_team:
#      departed`, is counted and disclosed on its own line, and is asserted by no
#      counter (nothing can ever write it again). Measured 2026-12-04: 63 of 94
#      prefixes were of that class, 82% of the asserted-stale set. The archives
#      are NOT erased by this — that is #15104 Decision 1(A), still owed.
#   2. GET /status (classify: connect-fail → APP_DOWN; app-503/429 → up)
#   3. kill-switch check — a DISABLED sweep is NOT automatically intentional:
#      config_error → SWEEP_CONFIG_ERROR; storage_error → R2_UNLISTABLE (#3147:
#      the app is reachable and reporting, so this is the listing/measurement
#      tier, not unreachability); stale R2
#      pool → SWEEP_OFF_STALE; an unmeasurable pool is never read as fresh.
#      Only a genuinely deliberate pause (no config error, no storage error,
#      a MEASURED fresh pool) stays silent (#2796)
#   4. POST /backups/sweep (a held lock whose last real sweep is older than the
#      driver-down window, or is unverifiable while the pool holds data →
#      SWEEP_NO_COVERAGE)
#   4b. enabled-but-nothing — a sweep that backed up 0 teams while the R2 pool
#      holds team prefixes, or while the pool cannot be measured →
#      SWEEP_NO_COVERAGE, job red (#2796/#2823)
#   5. POST /backups/purge + /reconcile ride-along (skipped when the sweep
#      reported already_running; #2304 purge erases expired trash on the hourly
#      cadence — wired by #2317). #4612: a failed leg is filed as a dedup'd
#      PURGE_FAILED / RECONCILE_FAILED incident (and resolved by the leg's own
#      success), so a persistent ride-along failure is no longer log-only.
#      #11154: a persistently SKIPPED ride-along is escalation-tracked in a
#      durable R2 counter and files RIDE_ALONG_UNVERIFIED once the streak
#      reaches RIDE_ALONG_MAX_SKIP_RUNS (a single transient skip stays green).
#   6. POST /driver/heartbeat
#   7. self-heal: close an incident only on the evidence that proves it gone —
#      APP_DOWN / resolved SWEEP_CONFIG_ERROR / SWEEP_OFF_STALE on a completed
#      round trip; R2_UNLISTABLE on a whole-pool measurement (#3147 — R2_DOWN is
#      the WATCHER's now, cleared by ITS next positive reachability read;
#      `resolve_global` refuses a watcher-owned kind); WATCHER_DOWN on a fresh
#      watcher heartbeat; SWEEP_NO_COVERAGE on a run that actually backed up;
#      POOL_STALE on a WHOLE DR-COVERED POOL measured-fresh reading held for its
#      declared
#      recovery window (N consecutive runs; #4994, generalized per kind by
#      #3146 — see `recovery_streak_for`)
set -euo pipefail

API="${INTERNAL_API_URL:-}"
KEY="${FASTAPI_INTERNAL_KEY:-}"
STALE_MIN="${BACKUP_STALE_THRESHOLD_MIN:-90}"
# #2796: the "driver down" window (4 missed hourly runs) is the tripwire for a
# disabled-but-not-deliberate sweep. Same knob the daemon uses
# (tortoise/backup_config.py); already exported by registry-backup-cron.yml.
DRIVER_DOWN_MIN="${BACKUP_DRIVER_DOWN_THRESHOLD_MIN:-240}"
# The watcher's own staleness bound (minutes): ONE definition, shared by the §2
# supervision leg that FILES WATCHER_DOWN and the §0-scope gate that decides
# whether `per_team` is fresh enough to trust (#14981 review F1). Both legs read
# ONE DEFINITION of the bound, so the same watcher cannot be "not reporting" to
# one and "demonstrably alive AND recent" to the other. They do NOT share a
# payload: the §0a-scope probe below takes its OWN GET, deliberately (section 1
# `finish`es on an APP_DOWN arm and belongs after this leg, and a cached body
# would hide an app that died between the two reads) — what is shared is the
# BOUND, which is what makes the two verdicts comparable. The
# daemon polls every 600 s (`tortoise/backup_watcher.py`,
# `WatcherThread.__init__`'s `interval_seconds: int = 600`), so 30 is 3 missed
# polls — the conventional 2-3x heartbeat "suspect" threshold.
# ⛔ CITED BY NAME, NOT BY LINE (#14981 review F8, twice in one session): this
# anchor was `:1763`, then `:1770`, then `:1778` as comment blocks were added
# above it — each edit reddened a cite that had just been re-measured, which is
# the rot class the now-DELETED `tests/test_docs_citation_refs.py` recorded ("dead doc citations —
# cite the target by NAME ... or repair the line number"). The symbol cannot move.
# Deliberately NOT DRIVER_DOWN_MIN (240 = 24 missed polls), which bounds a
# different question: "has a sweep landed inside the driver-down window".
WATCHER_STALE_MIN="${BACKUP_WATCHER_STALE_MIN:-30}"
REPO="${GH_REPO:-daniel-ospina/tortoise}"
GH_TOKEN="${GITHUB_TOKEN:-}"
SIMULATE_APP_DOWN="${SIMULATE_APP_DOWN:-false}"
R2_ENDPOINT="https://${R2_ACCOUNT_ID:-}.r2.cloudflarestorage.com"

# aws CLI reads AWS_* env vars — bridge the R2_* names (review fix) and set
# the Cloudflare-required region (SigV4 fails without region=auto on R2).
export AWS_ACCESS_KEY_ID="${R2_ACCESS_KEY_ID:-}"
export AWS_SECRET_ACCESS_KEY="${R2_SECRET_ACCESS_KEY:-}"
export AWS_DEFAULT_REGION="${AWS_DEFAULT_REGION:-auto}"

# ── RUNTIME DEPENDENCY: the `aws` CLI (#12135) ─────────────────────────────
# EVERY R2 operation in this driver shells out to `aws s3api` — the create-once
# dedup object, the direct freshness listings, and every head/get/put/delete.
# That dependency is DECLARED in one place (.github/workflows/
# registry-backup-cron.yml, the "Ensure the AWS CLI" step) and VERIFIED here.
#
# It used to be inherited from the runner image, and the plan that chose it said
# so: "the `aws` CLI (preinstalled on ubuntu runners)"
# (docs/plans/2026-08-08-596-plan.md:229). That holds for GitHub-hosted
# `ubuntu-latest` and NOT for this fleet's self-hosted pool, which advertises the
# `ubuntu-latest` label without the CLI — measured run 43208529968 on
# pi-runner-cmux-x64-5: `aws: command not found` at r2_put_once, so the R2_DOWN
# filing could not write its dedup object and EVERY filing was refused while the
# run went on to sweep for 20 minutes. An undeclared, image-inherited dependency
# is invisible until a runner that lacks it takes the job.
#
# What happens when it is absent is deliberate (see the preflight below): the run
# is RED and says why ONCE, at the top; the R2 legs are skipped rather than
# attempted (an attempt only produces a misleading "conditional write rejected");
# and the SWEEP STILL RUNS, because this hourly job is the only hourly backup
# trigger there is and trading it for a nicer error would be a durability
# regression in the middle of a durability incident.
AWS_CLI_MISSING=0

log() { echo "[backup-driver] $*"; }
fail() { echo "[backup-driver] ERROR: $*" >&2; }
# #14981 review P2: `WATCHER_STALE_MIN` is a numeric BOUND consumed by two very
# different tests — a jq comparison in the scope gate (`--argjson max
# "$WATCHER_STALE_MIN"`) and a `[` test in the §2 `WATCHER_DOWN` age arm
# (`"$WATCHER_AGE_FLOOR" -gt "$WATCHER_STALE_MIN"`, floored to match the gate). A
# non-numeric value is not symmetric:
# jq exits 2 (⇒ scope gate UNKNOWN, over-alerting, harmless) while `[ -gt ]`
# simply ERRORS behind `2>/dev/null` (⇒ the age arm NEVER FIRES, silently
# disabling the supervision leg). Coerce once, here, so both readers get a
# number; the coercion is toward the ALERTING side (30 is the tighter bound) and
# it is logged rather than swallowed.
case "$WATCHER_STALE_MIN" in
  ''|*[!0-9]*)
    log "WARNING: BACKUP_WATCHER_STALE_MIN='${WATCHER_STALE_MIN}' is not whole minutes — using the 30m default"
    WATCHER_STALE_MIN=30
    ;;
esac
# #14981 review P2 (round 9): the digit test above is necessary and NOT
# sufficient — an all-digit value wider than the shell's integer still passes it
# and reproduces the exact divergence the coercion was written to remove, from
# the OTHER side: `[ "900" -gt "9999999999999999999999" ]` returns 2 (an
# overflow operand), which is FALSE under `if`, so §2's `WATCHER_DOWN` arm goes
# silent — while the scope gate's jq comparison compares fine and trusts a
# 900-minute-old snapshot as "demonstrably live and recent". So the two legs
# disagree AND neither logs anything. Bound the WIDTH before the range for the
# reason the sibling `SWEEP_TIMEOUT_S` guard states (the `[ "${#SWEEP_TIMEOUT_S}" -gt 4 ]`
# width test, #10234 round 3): four significant digits cannot overflow and covers
# every value in range.
#
# #14981 round-11 review P3: ZERO-PAD first. The width test counts characters, so
# a padded spelling of a legitimate bound (`00000`, `00030`) tripped it and was
# replaced by 30 — turning an operator's `0` into the 30-minute window, i.e. a
# LOOSENING (at bound 0 an age of 5 is stale and its classification is untrusted;
# at the substituted 30, neither holds), which is the one direction this gate
# must never take. Strip leading zeros, then measure width on the significant
# digits.
WATCHER_STALE_MIN="${WATCHER_STALE_MIN#"${WATCHER_STALE_MIN%%[!0]*}"}"
WATCHER_STALE_MIN="${WATCHER_STALE_MIN:-0}"
# Both arms below substitute 30, and BOTH SUBSTITUTIONS ARE TIGHTER THAN EVERY
# VALUE THEY CATCH: the width arm only ever catches a value above the 4-digit
# range (so above 1440), and the range arm catches only values above 1440. `0` is
# therefore HONOURED — the tightest legal bound — and nothing is ever coerced
# upward. Both arms log, so an operator can see the substitution.
if [ "${#WATCHER_STALE_MIN}" -gt 4 ] || [ "$WATCHER_STALE_MIN" -gt 1440 ]; then
  log "WARNING: BACKUP_WATCHER_STALE_MIN is above the 0-1440 minute range (or has more digits than the shell's integer can compare) — using the 30m default"
  WATCHER_STALE_MIN=30
fi
# #2796 (review guidance P2-3): the job must be RED whenever the pipeline is
# broken — i.e. whenever an incident was DETECTED this run, not only on the four
# kill-switch/no-coverage states. `file_alert` sets LOUD and every terminal exit
# goes through finish() or an explicit `exit 1` (#4612 corrected the earlier
# "every terminal exit goes through finish()" claim: the incidents that exit
# before finish() — the sweep-coverage arms and, since #4612, the ride-along
# arms — exit 1 directly). Silent ⟺ nothing was detected this run.
# #3907 review (P2): LOUD records the DETECTION, not a successful filing — a
# failed create keeps the job red while filing nothing — so the message must not
# claim "an incident was filed".
LOUD=0
finish() {
  if [ "${LOUD:-0}" = "1" ]; then
    log "loud run: a broken pipeline was detected — exiting RED"
    exit 1
  fi
  exit 0
}

# ── #2796 (review R2/R4): publication redaction ─────────────────────────────
# The driver PUBLISHES config_error/storage_error/last_sweep into a public
# GitHub issue + Telegram, and app error strings can embed secret material
# (historically `... must be base64 (got '<key prefix>'...)`; the source now
# emits a fingerprint, see tortoise/backup_config.py). Scrub credential SHAPES.
#
# Review round 3: the previous blanket `"[^"]{4,}"` rule redacted every quoted
# JSON KEY (destroying the diagnostic payload and mangling the JSON) while
# still missing DSN/URI passwords, Basic/Bearer headers and short tokens. The
# rules now target credential shapes and preserve lowercase JSON keys/values:
#   1. URI userinfo password     scheme://[user]:PASSWORD@host — matched
#                                greedily to the LAST `@` of the token, so an
#                                empty username (`docker://:pw@host` — this
#                                repo's canonical DSN) and a password
#                                containing `/` or `@` are both covered
#                                (same rule as #720's _mask_uri_userinfo)
#   2. schemeless userinfo       user:PASSWORD@host
#   3. Authorization header      Basic|Bearer|token|ApiKey|OAuth TOKEN
#   4. credential PREFIX         ghp_…, github_pat_…, glpat-…, AKIA… (ANY length,
#                                so a short or line-split PAT cannot survive)
#   5. sensitive-key assignment  *_KEY=value, "api_key":"value", token: value,
#                                password='quoted value', PGPASSWORD=pw, apikey=pw
#                                (suffix-anchored, so `patch:`/`compatible:`/
#                                `author:` are not false positives; the value
#                                class consumes a whole quoted string — balanced
#                                OR unterminated — so a spaced secret cannot
#                                leave an unredacted tail; the key class spans
#                                `-`/`.` for `"x-api-key":"…"` and matches a
#                                separator-less prefix like `PGPASSWORD`. This
#                                over-redacts words that merely end in a suffix
#                                (`hockey:`); that is the documented fail-safe
#                                direction for a public body.)
#   6. quoted single token       the historical `(got 'AbCdEfGh')` leak vector
#   7. quoted long token         ≥20 b64/hex-ish, so `"TimeoutError"`,
#                                `"g_deadbeef01"` and `"graph_error_streaks"`
#                                stay readable
#   8. bare token-like run ≥20   a 22-char token escaped the earlier ≥24 floor
#   9. filesystem path
#
# Known residual (bounded, documented in docs/ops/registry-backup-dr.md): a
# secret with NO recognisable prefix that is split by raw whitespace into
# fragments each <20 chars. The primary control is at the SOURCE — the three
# key-parsing sites emit a sha256 fingerprint, never the raw value.
redact() { # text -> text safe for a public issue body / public Actions log
  printf '%s' "$1" | tr '\n\r\t' '   ' | sed -E \
    -e 's/\\"/"/g' \
    -e 's#([A-Za-z][A-Za-z0-9+.-]*://)[^[:space:]]*@#\1<redacted>@#g' \
    -e 's#([A-Za-z0-9_.-]+:)[^[:space:]]*@#\1<redacted>@#g' \
    -e 's/(Basic|Bearer|token|ApiKey|OAuth)[[:space:]]+[A-Za-z0-9+/=_.-]+/\1 <redacted>/Ig' \
    -e 's/(^|[^A-Za-z0-9_])(ghp_|gho_|ghu_|ghs_|ghr_|github_pat_|glpat-|xox[baprs]-|AKIA|ASIA|sk-)[^[:space:]]*/\1\2<redacted>/g' \
    -e "s/([A-Za-z0-9_.-]*(KEY|TOKEN|SECRET|PASSWORD|PASSWD|PAT|AUTH|CREDENTIAL|APIKEY|DSN)[[:space:]]*[=:][[:space:]]*)(\"[^\"]*\"|'[^']*'|\"[^\"]*|'[^']*|[^[:space:]\"']+)/\\1<redacted>/Ig" \
    -e 's/("[A-Za-z0-9_.-]*(KEY|TOKEN|SECRET|PASSWORD|PASSWD|PAT|AUTH|CREDENTIAL|APIKEY|DSN)"[[:space:]]*:[[:space:]]*)"[^"]*"/\1"<redacted>"/Ig' \
    -e "s/'([^']{6,})'/'<redacted>'/g" \
    -e 's/"([A-Za-z0-9+/=_.-]{20,})"/"<redacted>"/g' \
    -e 's/[A-Za-z0-9+/_.=-]{20,}/<redacted>/g' \
    -e 's#(/[A-Za-z0-9._-]+){3,}#<path>#g' || true
}
redact_truncate() { # text max_chars — redact BEFORE truncating (a secret must
  # not be cut into a sub-threshold fragment that escapes the run rules).
  redact "$1" | head -c "$2"
}

if [ -z "$API" ] || [ -z "$KEY" ]; then
  fail "INTERNAL_API_URL / FASTAPI_INTERNAL_KEY not set"
  exit 1
fi
if [ -z "$GH_TOKEN" ]; then
  # Review (Config/R2b): GitHub Actions does NOT export GITHUB_TOKEN into step
  # envs — the cron workflow must pass it explicitly. Without it every incident
  # POST/close is a 401, so the "loud" channel is dead while the job can still
  # look green. Fail closed.
  fail "GITHUB_TOKEN not set — DR incidents cannot be filed or closed; refusing to run blind"
  exit 1
fi
# ── runtime dependency preflight (#12135) ──────────────────────────────────
# `command -v` alone is not enough: a shim that exists and cannot EXECUTE fails
# the same way one step later, so probe the binary itself.
if ! command -v aws >/dev/null 2>&1 || ! aws --version >/dev/null 2>&1; then
  AWS_CLI_MISSING=1
  # LOUD records the DETECTION, so this run is RED even though the filing that
  # the same missing binary would have carried is refused below.
  LOUD=1
  fail "the aws CLI is NOT installed on this runner — every R2 leg is unavailable (create-once dedup, direct freshness listings, head/get/put/delete), so NO incident can be filed or resolved this run. The R2 state is UNKNOWN, not healthy, and it is NOT evidence that R2 is down. Continuing so the hourly sweep still runs; this run exits RED. Install step: '.github/workflows/registry-backup-cron.yml' -> 'Ensure the AWS CLI' (bash .github/scripts/ensure-aws-cli.sh). See #12135."
fi

# ── dedup helpers (R2 create-once + GH-search fallback) ─────────────────────
GH_SEARCH_FAILED_SENTINEL="__gh_search_failed__"
# #15132: ONE per-run snapshot of the open `dr:backup` issues, read through the
# plain REST list endpoint (`GET /repos/{repo}/issues`, core quota 5,000/h).
# The pre-fix driver issued one `/search/issues` query per incident kind — a
# burst of 8 Search-API calls in ~4s against a 30 req/min limit — so EVERY
# resolve leg failed 403 and no DR incident could ever auto-close. The snapshot
# is a temp file (NOT a shell variable) because `gh_find_open` is read through a
# command substitution (`num="$(gh_find_open …)"`), i.e. in a subshell: a
# parent-shell variable would never be visible to the caller. `gh_create_issue`
# and `gh_close` keep it accurate when this run mutates an issue.
GH_OPEN_SNAPSHOT_FILE="$(mktemp "${TMPDIR:-/tmp}/registry-cron-open.XXXXXX")"
GH_OPEN_SNAPSHOT_DETAIL="$(mktemp "${TMPDIR:-/tmp}/registry-cron-open-detail.XXXXXX")"
GH_OPEN_LIST_PAGE_CAP="${GH_OPEN_LIST_PAGE_CAP:-50}"
trap 'rm -f "${GH_OPEN_SNAPSHOT_FILE}" "${GH_OPEN_SNAPSHOT_DETAIL}"' EXIT
r2_head() { # key -> 0 when the object EXISTS
  aws s3api head-object --endpoint-url "$R2_ENDPOINT" \
    --bucket "$R2_BUCKET" --key "$1" >/dev/null 2>&1
}
# Alert dedup keys (#2844). A subject-less (platform-scoped) incident is written
# by TWO implementations: this driver and the server-side AlertStore
# (tortoise/alert_store.py). They must agree on ONE key, or the R2 create-once is
# not a single linearization point: each writer wins its own object and files its
# own issue, and a resolve that deletes only one spelling strands the other
# carrying a CLOSED issue's number — whose 412 branch then re-files an incident
# that was just resolved.
#   canonical: ops/alerts/{KIND}/{subject}.json, `_` when there is no subject
#              (the spelling tortoise/alert_store.py writes)
#   legacy:    ops/alerts/{KIND}/global.json — this driver's pre-#2844 spelling
# Read and delete paths consult ALL spellings, so objects already in R2 are
# adopted and cleaned up rather than stranded. Subject-scoped incidents have
# exactly one key and are never crossed with another subject (#2375).
kind_owner() { # kind -> the writer whose probes cover this kind's recovery (#3127)
  # Mirrors AlertStore.KIND_OWNERS (tortoise/alert_store.py). The two MUST
  # agree — test_kind_owner_contract_with_driver pins them. Resolution authority
  # is evidence-gated: a writer whose probes do NOT cover the failing dependency
  # must never clear the incident, or a real fault is marked recovered and the
  # owner re-files it every run.
  case "$1" in
    # driver: its own R2 preflight + /status.storage_error + a measured pool.
    # #3147: R2_UNLISTABLE (R2 answers but the pool cannot be listed) is
    # driver-owned — the recovery evidence is the WHOLE-POOL measurement
    # (preflight OK + storage_error clear + R2_LIST_OK=1) and the driver is the
    # only surface that performs it. R2_DOWN moved to the watcher below:
    # reachability is a condition its own R2 read also tests.
    R2_UNLISTABLE|APP_DOWN|WATCHER_DOWN|SWEEP_CONFIG_ERROR|SWEEP_OFF_STALE|SWEEP_NO_COVERAGE|LIVENESS_NO_WORK)
      echo driver ;;
    # #3412: the app-side ALERT PATH. Driver-owned because the driver is the
    # only surface that reads `/status.alert_deferred` — the recovery evidence
    # is "no deferral within the app's own window", measured from here. The app
    # cannot clear it: the process that defers filings is the process whose
    # channel is deaf, so its silence is not evidence of recovery.
    ALERTER_DOWN)
      echo driver ;;
    # #4994: the POOLED pool-stale incident. Driver-owned because the driver is
    # its filer AND the only surface whose probe covers its recovery (the
    # direct-R2 freshness leg, whole pool). It is deliberately NOT `STALE`: the
    # per-tenant residual stays watcher-owned, because the watcher resolves
    # per ORG in-process while the driver cannot — a per-tenant incident filed
    # here would never close (#5047 ruling, 2026-09-24).
    POOL_STALE)
      echo driver ;;
    # #4612: a ride-along leg's OWN success is the recovery evidence — the
    # driver is the only surface that invokes the leg, so it is the only writer
    # whose probe covers the recovery condition. The kind and the run-scoped
    # shell FLAG of the same spelling (PURGE_FAILED/RECONCILE_FAILED, declared in
    # §4) are different layers: the flag drives the terminal exit, the kind drives
    # the issue. They are set together in one branch — never one without the other.
    PURGE_FAILED|RECONCILE_FAILED|RIDE_ALONG_UNVERIFIED)
      echo driver ;;
    # watcher: archive/stamp freshness + the driver heartbeat, read in-process.
    # #3147: R2_DOWN (the REACHABILITY tier) belongs here too — the watcher's
    # own R2 read IS a reachability probe, so it can legitimately clear the kind
    # it can evidence (indicator 2). It cannot clear R2_UNLISTABLE, which is
    # driver-owned: the watcher's probe measures reachability, not the pool's
    # measurement, so it may file the tier but not clear it (#8422).
    STALE|NEVER_BACKED_UP|METADATA_LOST|BACKUP_SET_MISSING|DRIVER_DOWN|R2_DOWN)
      echo watcher ;;
    # app: the drill resolves on its own success signal.
    RESTORE_DRILL_FAILED)
      echo app ;;
    *) echo unspecified ;;
  esac
}
alert_key() { # kind id -> the canonical dedup key for this incident
  local kind="$1" id="${2:-}"
  # #2844 (round-7 P2): canonicalization is for the EMPTY — subject-less — id
  # ONLY. `global` is this driver's pre-#2844 spelling of that same
  # subject-less incident, so it survives below as a legacy READ/DELETE alias
  # (see alert_keys_all), but it is NOT canonicalized here. Every PLATFORM call
  # site therefore passes `""`, never the literal "global".
  if [ -z "$id" ]; then
    printf 'ops/alerts/%s/_.json\n' "$kind"
    return 0
  fi
  # #3402: a REAL subject whose NAME is a platform spelling writes the ESCAPED
  # key, exactly as `AlertStore._key()` does. The platform spelling belongs to
  # the subject-less incident, and one key for two incidents is the #2844 defect
  # this pair exists to prevent; `#` is outside the id grammar, so no subject can
  # spell this key. No call site passes a subject today (this driver files
  # platform incidents only) — this is the CROSS-LANGUAGE contract with
  # `AlertStore._keys()`, pinned by case 67, so the two writers cannot drift.
  case "$id" in
    global|_) printf 'ops/alerts/%s/%s#subject.json\n' "$kind" "$id" ;;
    *) printf 'ops/alerts/%s/%s.json\n' "$kind" "$id" ;;
  esac
}
alert_keys_all() { # kind id -> the canonical key + every legacy spelling
  local kind="$1" id="${2:-}"
  alert_key "$kind" "$id"
  # #2844: `global.json` is the pre-#2844 spelling of a SUBJECT-LESS incident,
  # so it is a legacy alias of the EMPTY id only — never a sibling spelling of a
  # real subject's own key.
  if [ -z "$id" ]; then
    printf 'ops/alerts/%s/global.json\n' "$kind"
  elif [ "$id" = "global" ] || [ "$id" = "_" ]; then
    # #3402: the same mirror for a REAL subject of that name — a pre-#3402
    # sentinel for it lives AT the platform spelling, so that spelling is a
    # legacy READ/DELETE alias of it. Orphaning it files a duplicate.
    printf 'ops/alerts/%s/%s.json\n' "$kind" "$id"
  fi
}
body_subject() { # body -> the SUBJECT it names (empty for none); rc 1 when unattributable
  # Both spellings of the same value: `team_id` is what this repo's writers
  # stamp, `org_id` the name main's deployed writers used. A `team_id` that does
  # not NAME a subject must fall through to `org_id`, exactly as it does in
  # `AlertStore._owns_state` — else the two writers disagree about one body, and
  # one adopts or deletes the other's sentinel.
  #
  # `named` states the rule in ONE place: a field names a subject only when it
  # carries a NON-EMPTY STRING. That is what the store does, and it is NOT what
  # jq's `//` does on its own (`//` falls through only on null/false, so the
  # naive form reads `""`, `0`, `[]` or `{}` as an answer, while Python's `or`
  # falls through on all of those and short-circuits on a truthy `true`).
  #
  # It FAILS on a body that cannot be attributed to anyone — not a JSON object
  # (garbage, a truncated write, a bare `null`/array) or an EMPTY object — rather
  # than printing "": `_read_json` yields `{}` for those bytes and `_owns_state`
  # answers "claims nothing", so swallowing it here would make the driver own an
  # object the store refuses — exactly the split-brain this predicate prevents.
  local raw="${1:-}"
  if [ -z "$raw" ]; then return 1; fi
  printf '%s' "$raw" | jq -e -r '
    def named: if type == "string" then . else "" end;
    if type != "object" or length == 0 then error("not an attributable sentinel body")
    else (.team_id | named) as $t
      | if $t != "" then $t else (.org_id | named) end
    end' 2>/dev/null
}
object_owner_state() { # id body -> 0 OWNED, 1 FOREIGN (names another), 2 UNATTRIBUTABLE
  # The ONE body predicate, mirroring `AlertStore._owns_state`. An object's KEY
  # cannot say which incident it belongs to when a real subject is named a
  # platform spelling (`global`/`_`), so every adopt / delete / streak path asks
  # this instead. THREE outcomes, because they have three different answers:
  #
  #   * OWNED          - this incident's: adopt it, count it, delete it.
  #   * FOREIGN        - the body names ANOTHER incident: never adopt, overwrite,
  #                      count or delete it.
  #   * UNATTRIBUTABLE - not a JSON object, an empty object, or an empty string:
  #                      it claims nothing, so it is neither a foreign claimant
  #                      nor proof of ownership. Each caller states its policy,
  #                      and they differ on purpose:
  #                        ADOPT   takes OWNED and UNATTRIBUTABLE (the store takes
  #                                the unattributable case too - `_read_json`
  #                                folds it to `{}` and the create path treats
  #                                that as nothing), and never FOREIGN.
  #                        DELETE  removes everything except FOREIGN and a body
  #                                it could not READ: an object that names nobody
  #                                is not another incident's dedup point, so
  #                                clearing it lets the next occurrence file.
  #                        STREAK  reads and writes only OWNED - a count on an
  #                                object we cannot attribute is not ours to move.
  #
  # The caller owns the fourth case, ABSENT, which is not a body at all:
  # `r2_get_state` reports it (rc 1), so absence is never an occupancy claim.
  local id="${1:-}" raw="${2:-}" bsubj
  if [ -z "$raw" ]; then return 2; fi
  if ! bsubj="$(body_subject "$raw")"; then return 2; fi
  if [ -z "$id" ]; then
    # The PLATFORM incident owns only a sentinel that names no subject.
    if [ -z "$bsubj" ]; then return 0; fi
    return 1
  fi
  case "$id" in
    # A reserved NAME shares its spelling with the platform, so it owns only a
    # sentinel that names IT.
    global|_)
      if [ "$bsubj" = "$id" ]; then return 0; fi
      return 1 ;;
    # Any other subject owns its own spelling outright - no other incident can
    # spell it, so a sentinel there predating the field is still its own.
    *) return 0 ;;
  esac
}
object_owned_by() { # id body -> 0 only when PROVEN this incident's
  object_owner_state "${1:-}" "${2:-}"
}
# ── #3146: recovery thresholds (hysteresis) ─────────────────────────────────
# A single healthy poll must not clear an incident. Recovery is an explicit
# HYSTERESIS condition — N CONSECUTIVE healthy observations — and the count
# rides ON the incident's own sentinel (`healthy_streak`, a field beside
# `issue_number`), so it is created with the incident and dies with it at
# delete-to-resolve. A separate state object could be stranded and would then
# clear a freshly re-filed recurrence.
#
# The window is declared per kind in tortoise/incident_kinds.py
# (`KindSpec.resolve_streak`) and this is its bash MIRROR. The two MUST agree —
# a cross-language contract test pins them beside
# `test_kind_owner_contract_with_driver`.
recovery_streak_declared() { # kind -> the DECLARED window (no env overrides)
  local kind="$1"
  case "$kind" in
    # The threshold-driven DR plane: the kinds whose recovery condition is a
    # bounded measurement that can hover at its boundary (a reachability probe,
    # an archive's age against the staleness threshold, a heartbeat against its
    # window, a whole-pool freshness reading). Two consecutive healthy
    # observations, matching the #4994/#5047 POOL_STALE precedent.
    # #3147 split R2 into two tiers — both are bounded measurements, so both
    # carry the window (R2_DOWN is the watcher-owned reachability tier,
    # R2_UNLISTABLE the driver-owned listing tier).
    # #8040: ENUM_DELTA's COLLAPSE form is the same kind of bounded measurement
    # (`<= half the census high-water mark`), so it hovers at its boundary too:
    # 112 peak, a run at 50 fires, a run at 57 emits nothing, and a
    # single-reading resolve would close it with 55 of 112 orgs still gone. The
    # zero form inherits the window harmlessly (its recovery is one-way) and it
    # suppresses a flapping enumeration's open/close pairs.
    # #14407: the two abuse kinds a RULE EPISODE can file. Their recovery
    # condition is R1/R2's bounded sliding-window measurement, which hovers at
    # its threshold exactly like the DR plane above — so the engine needs
    # consecutive clean observations, not one. These two rows are INERT here
    # (this sweep never resolves an abuse kind; `notify.resolve_abuse_episode`
    # does), mirrored only so the two declarations cannot drift and the
    # cross-language contract test keeps ONE window policy.
    R2_DOWN|R2_UNLISTABLE|APP_DOWN|WATCHER_DOWN|SWEEP_CONFIG_ERROR|SWEEP_OFF_STALE|SWEEP_NO_COVERAGE|POOL_STALE|PURGE_FAILED|RECONCILE_FAILED|STALE|NEVER_BACKED_UP|METADATA_LOST|BACKUP_SET_MISSING|DRIVER_DOWN|ENUM_DELTA|ABUSE_FLAG_RAISED|abuse_review_needed|ALERTER_DOWN)
      echo 2 ;;
    # Everything else keeps the pre-#3146 behaviour (one healthy poll clears):
    # notably the human-triggered resolves and the app-owned kinds whose trigger
    # already carries its own threshold.
    *) echo 1 ;;
  esac
}
_coerce_streak() { # value origin -> n on stdout; EMPTY when unusable (warned)
  # A non-integer OR a NEGATIVE value is IGNORED with a warning (the declared
  # value stands); `0` (and its signed spelling `-0`, which IS zero) is read as
  # 1 with a warning, because a window of zero would mean "never resolve". A
  # negative value is a typo, not the deliberate "clear now" spelling (that is
  # the explicit `1`), so it must not silently defeat the hysteresis — and this
  # MUST match the Python `_coerce_streak` on every case (the cross-language
  # contract test pins them; the two used to disagree on a negative value).
  # The warning goes to STDERR: this function's stdout is captured, and a
  # warning on stdout would become a bogus window value.
  local value="${1:-}" origin="${2:-}" n digits shown
  # Trim surrounding whitespace first, to match the Python twin's
  # `str(value).strip()`: without it `STALE= 3` is 3 in the store and IGNORED in
  # the driver, so one env var selects two different recovery windows.
  value="${value#"${value%%[![:space:]]*}"}"
  value="${value%"${value##*[![:space:]]}"}"
  shown="$value"
  # An optional leading `-` followed by digits is an integer; anything else
  # (empty, letters, an embedded `-`) is not. Validating the SHAPE first keeps
  # the `-lt` comparison below from being handed a non-numeric string.
  digits="${value#-}"
  case "$digits" in
    ''|*[!0-9]*)
      log "ALERT_RECOVERY_STREAK config ${origin}=${shown} is not an integer — ignoring it" >&2
      return 0 ;;
  esac
  case "$value" in
    -*)
      # All-zero digits under a sign is ZERO (Python's ``int("-0") == 0``), not
      # a negative window: normalise it to `0` so the below-1 clamp below reads
      # it as 1, exactly like the Python twin. Any other negative is ignored.
      case "$digits" in
        *[!0]*)
          log "ALERT_RECOVERY_STREAK config ${origin}=${shown} is negative — ignoring it (the declared window stands; use 1 to deliberately clear now)" >&2
          return 0 ;;
        *) value=0 ;;
      esac ;;
  esac
  n="$value"
  if [ "$n" -lt 1 ]; then
    log "ALERT_RECOVERY_STREAK config ${origin}=${shown} is below 1 — reading it as 1 (a window of 0 would mean 'never resolve')" >&2
    n=1
  fi
  printf '%s' "$n"
}
recovery_streak_for() { # kind -> the EFFECTIVE window (declared, env-overridable)
  # Precedence, highest first: ALERT_RECOVERY_STREAK (all kinds; the "clear now"
  # emergency lever) > ALERT_RECOVERY_STREAKS (per kind) > BACKUP_POOL_RESOLVE_STREAK
  # (the legacy POOL_STALE-only knob, #4994) > the declared value.
  local kind="$1" n="" pair name value
  n="$(recovery_streak_declared "$kind")"
  if [ "$kind" = "POOL_STALE" ] && [ -n "${BACKUP_POOL_RESOLVE_STREAK:-}" ]; then
    value="$(_coerce_streak "$BACKUP_POOL_RESOLVE_STREAK" BACKUP_POOL_RESOLVE_STREAK)"
    [ -n "$value" ] && n="$value"
  fi
  if [ -n "${ALERT_RECOVERY_STREAKS:-}" ]; then
    local IFS=','
    for pair in $ALERT_RECOVERY_STREAKS; do
      # A pair without `=` names no kind's window — skip it exactly as the
      # Python twin does, rather than warning about "not an integer".
      case "$pair" in *=*) ;; *) continue ;; esac
      name="${pair%%=*}"
      # Trim the kind name too (Python's `name.strip()`), so `STALE =3` names
      # STALE on both sides rather than only in the store.
      name="${name#"${name%%[![:space:]]*}"}"
      name="${name%"${name##*[![:space:]]}"}"
      [ "$name" = "$kind" ] || continue
      value="$(_coerce_streak "${pair#*=}" ALERT_RECOVERY_STREAKS)"
      [ -n "$value" ] && n="$value"
    done
    IFS=' '
  fi
  if [ -n "${ALERT_RECOVERY_STREAK:-}" ]; then
    value="$(_coerce_streak "$ALERT_RECOVERY_STREAK" ALERT_RECOVERY_STREAK)"
    [ -n "$value" ] && n="$value"
  fi
  printf '%s' "$n"
}
alert_streak_get() { # kind id -> the highest healthy_streak across spellings
  local kind="$1" id="${2:-}" k body n best=0
  while IFS= read -r k; do
    body="$(r2_get "$k")"
    # #3402: a spelling can hold ANOTHER incident's sentinel (a real subject
    # named `global`/`_` lives at the platform's). Reading its recovery count
    # would let the platform's healthy readings clear that team's window.
    object_owned_by "$id" "$body" || continue
    # `.fresh_streak` is the driver's pre-generalization spelling (#4994), read
    # as a fallback for one deploy cycle: an object written by the still-deployed
    # driver must not read as "no count" and clear a window early.
    n="$(printf '%s' "$body" | jq -r 'if type == "object" then ((.healthy_streak // .fresh_streak) // 0) else 0 end' 2>/dev/null || echo 0)"
    case "$n" in ''|*[!0-9]*) n=0 ;; esac
    [ "$n" -gt "$best" ] && best="$n"
  done < <(alert_keys_all "$kind" "$id")
  printf '%s' "$best"
}
alert_streak_set() { # kind id n -> 0 when a count WAS persisted, 1 when none could be
  local kind="$1" id="${2:-}" n="$3" k body tmp wrote=1
  # #12135: same undeclared dependency, and the same rule — do not shell out to a
  # binary we already know is absent. "1" is the honest answer (no count could be
  # persisted); callers already treat it as unenforceable, never as a zero.
  if [ "${AWS_CLI_MISSING:-0}" = "1" ]; then return 1; fi
  while IFS= read -r k; do
    body="$(r2_get "$k")"
    # #3402: never write a recovery count into ANOTHER incident's sentinel — the
    # mirror of the read guard above (a fabricated count clears the wrong window).
    object_owned_by "$id" "$body" || continue
    # Never fabricate a count on an object that cannot carry one: a placeholder
    # (filing deferred) or an unreadable body writes NOTHING. An unreadable body
    # must never be read as "the count is 0 either way", because it could
    # overwrite the authoritative dedup object with a fabricated one.
    printf '%s' "$body" | jq -e 'type == "object" and (.issue_number != null)' >/dev/null 2>&1 || continue
    tmp="$(mktemp)"
    if printf '%s' "$body" | jq -c --argjson s "$n" '.healthy_streak = $s' > "$tmp" 2>/dev/null; then
      aws s3api put-object --endpoint-url "$R2_ENDPOINT" --bucket "$R2_BUCKET" \
        --key "$k" --body "$tmp" >/dev/null 2>&1 && wrote=0
    fi
    rm -f "$tmp"
  done < <(alert_keys_all "$kind" "$id")
  return "$wrote"
}
r2_put_once() { # key body_file -> 0 created, 1 already exists, 2 UNRESOLVED (loud)
  # #3032: mirror the Python twin (hosted_backup.create_if_not_exists) — a
  # rejected conditional write must never silently degrade the dedup AUTHORITY
  # into the fail-open GitHub title search. The pre-#3032 shape collapsed every
  # failure (412 race, unsupported `--if-none-match`, transport error, proxy)
  # into "the object already exists", so on a runner whose client rejects the
  # flag NO dedup object was ever created and dedup rested entirely on the
  # unverified search (the #2828 class).
  local out=""
  if out="$(aws s3api put-object --endpoint-url "$R2_ENDPOINT" \
    --bucket "$R2_BUCKET" --key "$1" --body "$2" --if-none-match "*" 2>&1)"; then
    return 0
  fi
  case "$out" in
    # The expected create-once race: the object already exists (S3 412).
    # Match the ERROR MARKERS only — a bare `*412*` would also match a
    # request-id / byte-count / timestamp in an unrelated failure and report
    # "exists" without ever HEAD-checking (review).
    *PreconditionFailed*|*"At least one of the pre-conditions"*) return 1 ;;
  esac
  # Conditional writes unsupported (or another error): fall back to the
  # HEAD-check — the object's EXISTENCE decides, exactly like the Python twin
  # (hosted_backup.create_if_not_exists). An AMBIGUOUS HEAD (absent read or a
  # read that failed) must NOT be followed by a blind unconditional put: it
  # could overwrite a concurrent writer's object and reset its issue_number to
  # null — the duplicate-risk class #3029 removes. Report unresolved instead.
  if r2_head "$1"; then return 1; fi
  # Include the (truncated) AWS cause: "conditional write rejected" alone cannot
  # distinguish an aws CLI that lacks --if-none-match (where this runner files
  # NOTHING and is red every hour) from broken creds or a transient network
  # fault — each needs a different operator action (final-cycle review P2).
  cause="$(printf '%s' "${out:-}" | tr '\n' ' ' | cut -c1-200)"
  fail "r2_put_once: could not create nor confirm $1 — conditional write rejected (${cause:-no output}) and the HEAD-check could not confirm absence. Dedup is unverified; refusing a blind put."
  return 2
}
r2_get() { # key -> body (empty on failure)
  # `get-object ... /dev/stdout` ALSO emits the CLI's response-metadata JSON on
  # stdout, so capture into a temp file and read only the body back.
  local tmp rc=0
  tmp="$(mktemp)"
  if ! aws s3api get-object --endpoint-url "$R2_ENDPOINT" --bucket "$R2_BUCKET" \
      --key "$1" "$tmp" >/dev/null 2>&1; then
    rc=1
  fi
  if [ "$rc" = "0" ]; then cat "$tmp"; fi
  rm -f "$tmp"
}
r2_get_state() { # key -> body on stdout; rc 0 read OK, 1 ABSENT, 2 READ FAILED
  # `r2_get` collapses ABSENT, UNREADABLE and a genuinely empty body into "", and
  # a caller deciding whether an object is SAFE TO ADOPT OR DELETE needs the three
  # told apart (#3402): an absent key is nothing to do, a failed read means
  # ownership is UNKNOWN (never take it), and an empty body claims nothing.
  # NoSuchKey is the only absence signal the CLI gives; everything else is a
  # failure, so an unmodelled error falls to 2 — the direction that keeps the
  # object.
  #
  # The body goes to a temp file because `get-object ... /dev/stdout` also prints
  # the CLI's response-metadata JSON on stdout — a JSON object concatenated onto
  # the body, which made a valid state object look like a multi-value document.
  local out err tmp
  err="$(mktemp)"
  tmp="$(mktemp)"
  if aws s3api get-object --endpoint-url "$R2_ENDPOINT" \
      --bucket "$R2_BUCKET" --key "$1" "$tmp" >/dev/null 2>"$err"; then
    cat "$tmp"
    rm -f "$tmp" "$err"
    return 0
  fi
  out="$(cat "$err" 2>/dev/null || true)"
  rm -f "$tmp" "$err"
  case "$out" in
    *NoSuchKey*|*"404"*) return 1 ;;
  esac
  return 2
}
r2_delete() { # key — delete-to-resolve (the alert_store lifecycle contract)
  aws s3api delete-object --endpoint-url "$R2_ENDPOINT" --bucket "$R2_BUCKET" --key "$1" >/dev/null 2>&1 || true
}
# ── the ONE GitHub HTTP primitive ───────────────────────────────────────────
# EVERY GitHub call in this driver goes through `_gh_curl`/`gh_request`. A bare
# `curl -sS` exits 0 on an HTTP 4xx/5xx — the #2140 deaf-monitor class: a 403
# was reported as a successful write, and a failed SEARCH read as "no open
# issue" → a duplicate (#2706). The status is therefore captured and REQUIRED;
# a transport failure collapses to `000` and is refused the same way.
#
# This driver keeps its OWN single primitive (curl, not `gh api`) rather than a
# fourth one-off per call site. #5019 owns re-pointing the remaining inline
# filers — this one included, whose dedupe is R2-object-aware — at the shared
# `auto-file-issue.sh` substrate; until then status-checking exists ONCE here.
GH_API="https://api.github.com"

_gh_curl() { # <out-file> <method> <path> [curl args…] -> HTTP code on stdout
  local out="$1" method="$2" path="$3"; shift 3
  curl -sS -o "$out" -w '%{http_code}' -X "$method" \
    -H "Authorization: Bearer $GH_TOKEN" -H "Accept: application/vnd.github+json" \
    "$@" "${GH_API}${path}" 2>/dev/null || echo 000
}

gh_request() { # <method> <path> [curl args…] -> body on stdout; 0 ONLY on 2xx
  local method="$1" path="$2"; shift 2
  local tmp code
  tmp="$(mktemp)"
  code="$(_gh_curl "$tmp" "$method" "$path" "$@")"
  case "$code" in
    2[0-9][0-9]) cat "$tmp"; rm -f "$tmp"; return 0 ;;
  esac
  rm -f "$tmp"
  return 1
}

# Brief, non-secret diagnostic from a GitHub error body: the `.message` field
# when the body is JSON, else a short raw snippet. Never echoes a credential —
# the diagnostic runs through the driver's ONE redactor (`redact_truncate`,
# which REDACT-BEFORE-TRUNCATES so a secret cannot be cut into a sub-threshold
# fragment that escapes the run rules; a local regex after `cut` leaked URL
# userinfo, `key=value` and `Bearer` shapes).
gh_error_snippet() { # <file> -> one-line snippet on stdout
  local f="$1" msg="" max=160
  if jq -e . "$f" >/dev/null 2>&1; then
    # a JSON body: only GitHub's `.message` is the diagnostic (a JSON array or
    # an object with no message is not an error document — render no snippet)
    msg="$(jq -r '.message // empty' "$f" 2>/dev/null || true)"
  else
    msg="$(cat "$f" 2>/dev/null || true)"
    max=120
  fi
  [ -n "$msg" ] || return 0
  redact_truncate "$msg" "$max"
}
gh_open_failure_note() { # <detail> -> write the per-run failure detail (no stdout: safe inside $(…))
  local f="${GH_OPEN_SNAPSHOT_DETAIL:-${TMPDIR:-/tmp}/registry-cron-open-$$.detail}"
  printf '%s' "$1" > "$f" 2>/dev/null || true
}
gh_search_failure_detail() { # -> bracketed diagnostic suffix for a failed open-issue read
  local f="${GH_OPEN_SNAPSHOT_DETAIL:-${TMPDIR:-/tmp}/registry-cron-open-$$.detail}" detail=""
  [ -r "$f" ] && detail="$(tr '\n\r\t' '   ' < "$f" 2>/dev/null | cut -c1-240 || true)"
  [ -n "$detail" ] && printf ' [%s]' "$detail"
  return 0
}

# ONE paginated read of the open `dr:backup` issues, through the REST list
# endpoint (core quota 5,000/h — not the Search API's 30 req/min). A non-2xx on
# ANY page, a non-array body, a malformed page, or a page-cap hit with more
# results outstanding is a FAILURE (non-zero): a partial pool must never be read
# as "the issue is not there", which files a duplicate or closes an unverified
# target (#3029 fail-closed). GitHub's issues endpoint returns PULL REQUESTS as
# issues too — entries carrying `.pull_request` are dropped so a DR PR whose
# title matches the incident shape can never be adopted (and later closed).
# The walk stops when a page carries fewer than `per_page` raw entries; that
# count is taken BEFORE the PR filter because the page size bounds the raw
# enumeration, not what survives filtering.
gh_list_open_dr_issues() { # -> JSON array of open non-PR dr:backup issues; non-zero on failure
  local page=1 items="[]" json part n tmp code snippet detail pcap
  pcap="${GH_OPEN_LIST_PAGE_CAP:-50}"
  # An UNVALIDATED page cap is a FAIL-OPEN (#3029's class): a non-numeric, 0,
  # or negative value makes `[ "$page" -le "$pcap" ]` error or be false on
  # iteration 1, so the walk performs ZERO requests and returns `[]` with exit
  # 0 — read by every caller as "no open incident" (duplicate filing / silent
  # non-resolve). Refuse it: an invalid bound means the walk's bound is unknown.
  case "$pcap" in ''|*[!0-9]*) pcap="" ;; esac
  if [ -z "$pcap" ] || [ "${#pcap}" -gt 3 ] || [ "$pcap" -lt 1 ]; then
    gh_open_failure_note "GH_OPEN_LIST_PAGE_CAP='${GH_OPEN_LIST_PAGE_CAP:-}' is not a positive page count — refusing an empty/unbounded snapshot walk"
    return 1
  fi
  tmp="$(mktemp)"
  # clear any stale detail from a previous failed read in this run
  gh_open_failure_note ""
  while [ "$page" -le "$pcap" ]; do
    code="$(_gh_curl "$tmp" GET "/repos/${REPO}/issues?labels=dr:backup&state=open&per_page=100&page=${page}")"
    case "$code" in
      2[0-9][0-9]) ;;
      *)
        case "$code" in ''|*[!0-9]*) code="000" ;; esac
        case "$code" in *[!0]*) ;; *) code="000" ;; esac
        snippet="$(gh_error_snippet "$tmp")"
        if [ "$code" = "000" ]; then
          detail="HTTP 000 — transport failure (no HTTP response)"
        else
          detail="HTTP ${code}"
        fi
        [ -n "$snippet" ] && detail="${detail} — ${snippet}"
        gh_open_failure_note "$detail"
        rm -f "$tmp"
        return 1 ;;
    esac
    json="$(cat "$tmp" 2>/dev/null || true)"
    n="$(printf '%s' "$json" | jq -r 'if type == "array" then length else "ERR" end' 2>/dev/null || echo ERR)"
    case "$n" in
      ''|*[!0-9]*)
        gh_open_failure_note "HTTP ${code} — malformed response (not a JSON array)"
        rm -f "$tmp"
        return 1 ;;
    esac
    if ! part="$(printf '%s' "$json" | jq -c '[.[] | select(.pull_request == null)]' 2>/dev/null)"; then
      gh_open_failure_note "HTTP ${code} — malformed response (could not filter open issues)"
      rm -f "$tmp"
      return 1
    fi
    if ! items="$(printf '%s\n%s' "$items" "$part" | jq -cs 'add' 2>/dev/null)"; then
      gh_open_failure_note "HTTP ${code} — malformed response (could not merge pages)"
      rm -f "$tmp"
      return 1
    fi
    [ "$n" -lt 100 ] && break
    if [ "$page" -ge "$pcap" ]; then
      gh_open_failure_note "HTTP ${code} — open dr:backup list exceeded ${pcap} pages (page ${page} still full); refusing a truncated snapshot"
      rm -f "$tmp"
      return 1
    fi
    page=$((page + 1))
  done
  rm -f "$tmp"
  printf '%s' "$items"
}

# The per-run snapshot: the first successful `gh_find_open` in a run fetches the
# list once; every later lookup reads this file (one REST call per run instead
# of eight Search calls). A failed fetch is NEVER cached, so a later call in the
# same run retries instead of reusing an empty "snapshot". An unreadable or
# non-array cache is discarded and refetched, never trusted.
gh_open_dr_snapshot() { # -> JSON array snapshot; non-zero on a FAILED fetch
  local cache="${GH_OPEN_SNAPSHOT_FILE:-${TMPDIR:-/tmp}/registry-cron-open-$$.json}" items tmp
  if [ -s "$cache" ]; then
    if jq -e 'type == "array"' "$cache" >/dev/null 2>&1; then
      cat "$cache"
      return 0
    fi
    rm -f "$cache" 2>/dev/null || true
  fi
  if ! items="$(gh_list_open_dr_issues)"; then
    return 1
  fi
  tmp="${cache}.tmp.$$"
  if printf '%s' "$items" > "$tmp" 2>/dev/null && mv -f "$tmp" "$cache" 2>/dev/null; then
    :
  else
    rm -f "$tmp" 2>/dev/null || true
  fi
  printf '%s' "$items"
}

# Keep the per-run snapshot accurate after this run mutates an issue. A
# snapshot we cannot update is invalidated (removed) so the next lookup
# refetches — NEVER kept stale, which could adopt a just-closed issue or miss a
# just-filed one.
gh_snapshot_add_issue() { # <number> <title> — after a successful CREATE
  local n="${1:-}" title="${2:-}" cache="${GH_OPEN_SNAPSHOT_FILE:-${TMPDIR:-/tmp}/registry-cron-open-$$.json}" tmp
  case "$n" in ''|*[!0-9]*) return 0 ;; esac
  [ -s "$cache" ] || return 0
  tmp="${cache}.tmp.$$"
  if jq -c --argjson n "$n" --arg t "$title" '. + [{"number":$n,"title":$t}]' "$cache" > "$tmp" 2>/dev/null \
      && mv -f "$tmp" "$cache" 2>/dev/null; then
    return 0
  fi
  rm -f "$tmp" 2>/dev/null || true
  rm -f "$cache" 2>/dev/null || true
  return 0
}
gh_snapshot_remove_issue() { # <number> — after a CONFIRMED close
  local n="${1:-}" cache="${GH_OPEN_SNAPSHOT_FILE:-${TMPDIR:-/tmp}/registry-cron-open-$$.json}" tmp
  case "$n" in ''|*[!0-9]*) return 0 ;; esac
  [ -s "$cache" ] || return 0
  tmp="${cache}.tmp.$$"
  if jq -c --argjson n "$n" '[.[] | select(.number != $n)]' "$cache" > "$tmp" 2>/dev/null \
      && mv -f "$tmp" "$cache" 2>/dev/null; then
    return 0
  fi
  rm -f "$tmp" 2>/dev/null || true
  rm -f "$cache" 2>/dev/null || true
  return 0
}

gh_find_open() { # kind id(subject) -> open issue number, "" when none, $GH_SEARCH_FAILED_SENTINEL when the search FAILED
  # #2375: subject-scoped — a bare kind match lets a per-graph issue
  # ("[DR] STALE — team_a:g_x") be adopted by a team-level incident ("… team_a")
  # and vice versa (the bare team subject is a PREFIX of the per-graph
  # subject); recovery then closes the WRONG issue and orphans its dedup
  # object (silent-loss cross-talk — the server side is subject-scoped since
  # #2313; the driver must match). SUBJECT-LESS incidents (id="") keep the
  # kind-only match (their titles carry prose, not the id); every platform call
  # site passes `""` since #2844. `global` is the pre-#2844 spelling of that
  # subject-less incident but is NOT aliased here — a real subject literally
  # named `global` must match on its own TITLE, or it could adopt (and later
  # close) an unrelated platform incident.
  #
  # #3029: an adoption match is an IDENTITY proof, never a recall filter.
  # GitHub search tokenized punctuation away, so `in:title "[DR] R2_DOWN"` also
  # matched an ordinary bug report ABOUT R2_DOWN (verified live: #2844), which
  # the resolver would then have adopted and closed. #15132 moved the read to
  # the REST list endpoint (no token search), but the EXACT title-shape check
  # stays: the list holds every open dr:backup issue, and the title contract
  # (mirrored in tortoise/github_issue.py::incident_title_matches) is what
  # rejects kind-prefix collisions, subject cross-talk, and a real subject named
  # `global`/`_` (#2375/#3402). The kind must follow `[DR] ` immediately, and a
  # subject must be the EXACT ` — ` segment after it. Subject-less ids ("") accept
  # the bare `[DR] KIND` title plus any trailing ` — prose`.
  #
  # The read is FAIL-CLOSED: a transport failure, an HTTP 4xx/5xx, a malformed
  # body, or a truncated page walk prints the GH_SEARCH_FAILED_SENTINEL instead
  # of nothing, so no caller can read it as "no incident" — the pre-#3029
  # `|| true` collapsed both into empty, which made `file_alert` file a duplicate
  # and let `resolve_global` close an unverified target. The sentinel rides
  # STDOUT (not a global) because callers read this function through a command
  # substitution, i.e. in a subshell.
  #
  # #4994: since the direct-R2 leg pools its per-tenant staleness, EVERY driver
  # call site now passes `""` (the platform, subject-less key). The subject
  # branch below is deliberately KEPT: the R2 dedup spelling is a contract
  # mirrored by `AlertStore._keys()` in Python, per-subject adoption is what the
  # watcher's per-org `STALE` relies on, and a future driver leg (e.g. a
  # per-team ride-along) may legitimately file a subject-scoped incident. Its
  # behaviour is pinned directly by the driver harness (case 68), not through a
  # filing — a grep for a bare `STALE` would match `POOL_STALE` and pass
  # vacuously.
  [ -n "$GH_TOKEN" ] || return 0
  local kind="$1" id="${2:-}" items
  # The per-run open-issue snapshot (one REST list walk per run, #15132); its
  # verification is still applied to the exact TITLE below, and it REFUSES on
  # a failed read ("" would read as "no incident" → duplicate).
  if ! items="$(gh_open_dr_snapshot)"; then
    printf '%s' "$GH_SEARCH_FAILED_SENTINEL"
    return 0
  fi
  printf '%s' "$items" | jq -r --arg k "$kind" --arg id "$id" '
    ("[DR] " + $k) as $p
    | [ .[]
        | (.title // "") as $t
        | select($t | startswith($p))
        | ($t[($p | length):]) as $rest
        | select(
            if ($id == "") then
              # #3402: a tail whose first segment is a PLATFORM SPELLING is the
              # title of a REAL subject (DR KIND — global), not of this
              # subject-less incident, and adopting it would close that issue.
              # Platform prose tails never start with a bare reserved name
              # (enabled=false…, 3 team …). Mirrors
              # github_issue.incident_title_matches.
              ($rest == "") or
              (($rest | startswith(" — ")) and
               (((($rest | ltrimstr(" — ")) | split(" — ")[0]) | . != "_" and . != "global")))
            else
              ($rest | startswith(" — "))
              and (($rest | ltrimstr(" — ") | split(" — ")[0]) == $id)
            end
          )
        | .number
      ][0] // empty' 2>/dev/null || { printf '%s' "$GH_SEARCH_FAILED_SENTINEL"; return 0; }
}
gh_issue_open() { # number -> 0 when OPEN or unknown; 1 when confirmed closed OR missing
  # #2796 (review R3/R4): the 412 dedup branch must trust the object over a GH
  # search, and must be able to tell a DELETED issue (404) from a transient
  # blip. A 404 is definitively gone → re-file (otherwise the recurrence is
  # swallowed forever). Rate-limit/5xx/network → assume OPEN, never duplicate.
  # ONE status-checked call via the primitive (the body and the code arrive
  # together, so the state read can never disagree with the code that admitted
  # it — the pre-fix code made TWO bare calls, the second of which could
  # answer a different body than the first).
  local n="${1:-}" tmp code state
  [ -n "$GH_TOKEN" ] && [ -n "$n" ] || return 0
  tmp="$(mktemp)"
  code="$(_gh_curl "$tmp" GET "/repos/${REPO}/issues/${n}")"
  case "$code" in
    404) rm -f "$tmp"; return 1 ;;   # definitively missing → re-file
    2[0-9][0-9]) : ;;
    *)   rm -f "$tmp"; return 0 ;;   # transport / rate-limit / 5xx → assume open
  esac
  state="$(jq -r '.state // empty' "$tmp" 2>/dev/null || true)"
  rm -f "$tmp"
  case "$state" in
    open) return 0 ;;
    "")   return 0 ;;   # unparseable body on a 200 → assume open
    *)    return 1 ;;   # closed
  esac
}
gh_comment() { # number body -> 0 ONLY when GitHub answered 2xx
  # #3907 review (P1): a bare `curl -sS …` exits 0 on an HTTP 4xx/5xx — the
  # comments endpoint answered 403 (secondary rate limit / missing `issues:
  # write` / abuse detection) with exit 0 in review, and with core quota at
  # 4,998. Called as `if gh_comment …`, that made gh_record_occurrence log
  # "recorded recurrence #N … (no duplicate filed)" while the issue carried NO
  # record at all — the #2140 deaf-monitor class this file already calls out.
  # So capture the status code and require a REAL 2xx via the ONE primitive
  # above; a transport failure (curl exits non-zero, no code) collapses to
  # `000` and is refused the same way.
  [ -n "$GH_TOKEN" ] || return 0
  gh_request POST "/repos/${REPO}/issues/$1/comments" \
    -d "$(jq -nc --arg b "$2" '{body:$b}')" >/dev/null
}
# #3907: a dedup no-op must still RECORD the occurrence. The pre-#3907 dedup
# paths logged and returned, so a driver firing hourly on ONE unchanged fault
# looked like a single quiet run in the issue — dedupe that hides the
# escalation converts "noisy" into "blind", and #3907's acceptance requires the
# recurrence to be visible on the issue. The count is read from the ISSUE (our
# own marked comments), never from the R2 dedup object: the object is shared
# with the server-side AlertStore, which rewrites it, so a counter kept there
# would be reset by the other writer.
OCCURRENCE_MARKER='<!-- dr-occurrence -->'
# The only author whose marked comment may be counted. The marker is not secret
# (the public comments API returns it verbatim), so a bare `contains($m)` let ANY
# third party post the marker and inflate the recurrence number — the one field
# of #3907 an outsider can corrupt. Filtering on the reserved bot login closes
# the over-count direction; the count may still under-report on a read failure,
# which only re-states a lower N (harmless).
OCCURRENCE_BOT_LOGIN='github-actions[bot]'
OCCURRENCE_MAX_PAGES=20
gh_occurrence_count() { # number -> integer (0 when unreadable: under-count, never fabricate)
  local n="${1:-}" page=1 total=0 body cnt len
  [ -n "$GH_TOKEN" ] && [ -n "$n" ] || { printf '0'; return 0; }
  while [ "$page" -le "$OCCURRENCE_MAX_PAGES" ]; do
    if ! body="$(gh_request GET "/repos/${REPO}/issues/${n}/comments?per_page=100&page=${page}")"; then
      printf '%s' "$total"; return 0
    fi
    cnt="$(printf '%s' "$body" | jq -r --arg m "$OCCURRENCE_MARKER" --arg login "$OCCURRENCE_BOT_LOGIN" \
      '[.[]? | select(((.user.login // "") == $login) and ((.body // "") | contains($m)))] | length' 2>/dev/null || true)"
    len="$(printf '%s' "$body" | jq -r 'if type == "array" then length else -1 end' 2>/dev/null || echo -1)"
    case "$cnt" in ''|*[!0-9]*) cnt=0 ;; esac
    case "$len" in ''|*[!0-9]*) len=-1 ;; esac
    total=$((total + cnt))
    [ "$len" -eq 100 ] || break
    page=$((page + 1))
  done
  printf '%s' "$total"
}
gh_record_occurrence() { # number kind id
  # Additive only: it comments and logs, and NEVER changes LOUD or the incident
  # lifecycle. A failing comment is logged, not fatal — the run is already RED
  # (file_alert set LOUD before any dedup branch), so the escalation the comment
  # records is never the sole carrier of the signal.
  local n="${1:-}" kind="${2:-}" id="${3:-}" count next
  [ -n "$n" ] || return 0
  count="$(gh_occurrence_count "$n")"
  case "$count" in ''|*[!0-9]*) count=0 ;; esac
  next=$((count + 1))
  if gh_comment "$n" "$(printf '🔁 **Recurrence #%s** — `[DR] %s — %s` observed again at `%s`. This incident is already tracked by this issue, so no duplicate was filed.\n\n%s' \
      "$next" "$kind" "${id:-_}" "$(date -u +%FT%TZ)" "$OCCURRENCE_MARKER")"; then
    log "dedup: recorded recurrence #${next} on issue #${n} (no duplicate filed)"
  else
    # Never fatal: LOUD is already set, so the run is RED without the comment —
    # the next run re-records (the count is derived from the issue, so nothing
    # is skipped). Say so rather than claiming a record that did not happen.
    log "dedup: recurrence comment on issue #${n} FAILED — the run is still RED; the next run re-records"
  fi
}
gh_close() { # number comment kind id -> 0 ONLY when the close was CONFIRMED 2xx
  [ -n "$GH_TOKEN" ] || return 0
  local kind="${3:-}" id="${4:-}" code="" _ost=0
  # #3907 review (P2) / #3029-#3031 class, cycle-2 review P1 — the shell twin of
  # the Python fix in alert_store.resolve_incident. The pre-fix close was
  # `curl … >/dev/null 2>&1 || true`, so a 403/5xx (or a transport failure) left
  # the issue OPEN while the driver believed it resolved — AND deleted the R2
  # sentinel, so the next recurrence re-adopted a stale issue and a human saw
  # "unresolved" indefinitely. The close must SUCCEED before we drop the dedup
  # object: deleting on a failed PATCH leaves the object gone while the issue
  # stays OPEN — the next run re-creates the object, adopts the still-open issue
  # and pages again, and `resolve_global` has already set the run green, so the
  # false all-clear is invisible. On a non-2xx the object is KEPT and the failure
  # is LOUD so the next hourly run retries.
  curl -sS -X POST -H "Authorization: Bearer $GH_TOKEN" -H "Accept: application/vnd.github+json" \
    "https://api.github.com/repos/${REPO}/issues/$1/comments" \
    -d "$(jq -nc --arg b "$2" '{body:$b}')" >/dev/null 2>&1 || true
  code="$(curl -sS -o /dev/null -w '%{http_code}' -X PATCH \
    -H "Authorization: Bearer $GH_TOKEN" -H "Accept: application/vnd.github+json" \
    "https://api.github.com/repos/${REPO}/issues/$1" -d '{"state":"closed"}' 2>/dev/null)" || code=""
  case "$code" in
    2*) : ;;
    *)
      LOUD=1
      fail "gh_close: closing issue #$1 returned HTTP ${code:-<no response>} — keeping the dedup object so the next run retries (the issue is still OPEN)"
      return 1 ;;
  esac
  # #15132: a CONFIRMED close removes the issue from this run's snapshot so a
  # later lookup in the same run cannot adopt (or re-close) the issue this close
  # just resolved.
  gh_snapshot_remove_issue "$1"
  # delete-to-resolve: drop the R2 dedup object so a RECURRENCE is a new
  # incident. Without this, file_alert's 412 branch would adopt the stale
  # object and silently swallow the recurrence (the #2796 class).
  if [ -n "$kind" ]; then
    # #2844: delete EVERY spelling of this incident's sentinel. Deleting one and
    # leaving the other strands it holding a closed issue's number, and the next
    # detection re-files the incident that was just resolved.
    # #3402: never delete an object whose BODY belongs to another incident —
    # that is that incident's sentinel, and deleting it strands its OPEN issue
    # (the next recurrence then files a duplicate, #2844 inverted).
    local _k _body
    while IFS= read -r _k; do
      _body="$(r2_get_state "$_k")" && _st=0 || _st=$?
      if [ "$_st" = "1" ]; then
        # ABSENT: the alias set names a spelling this incident routinely does not
        # hold (one of `_.json`/`global.json`), and absence is not a suspected
        # foreign sentinel — silence here, or the guard cries wolf on EVERY
        # resolve and the real cross-talk warning becomes indistinguishable.
        continue
      fi
      if [ "$_st" = "2" ]; then
        # The READ failed, so ownership is unknown — and taking another
        # incident's sentinel on a failed read is unrecoverable cross-talk (its
        # OPEN issue stranded, a duplicate on its next recurrence). Keep it and
        # say so.
        log "resolve: keeping ${_k} — its body could not be read, so it is not proven to be this incident's"
        continue
      fi
      # Delete-to-resolve unless the body names ANOTHER incident: that is the one
      # case where removing the object strands somebody else's open issue (a
      # duplicate on its next recurrence). An UNATTRIBUTABLE body names nobody,
      # so it is not another incident's dedup point (a sentinel that dedups
      # anything carries kind+issue_number) — removing it lets the next
      # occurrence file cleanly instead of adopting a corrupt object. A body
      # we could not READ is handled above and kept.
      object_owner_state "${id:-}" "$_body" && _ost=0 || _ost=$?
      if [ "$_ost" = "1" ]; then
        log "resolve: keeping ${_k} — its sentinel names ANOTHER incident (#3402)"
        continue
      fi
      r2_delete "$_k"
    done < <(alert_keys_all "$kind" "$id")
  fi
  return 0
}
resolve_global() { # kind comment — close an open global incident (no-op if none)
  local kind="$1" comment="$2" num="" owner="" window="" next_streak=0
  # #12135 review P1: without the aws CLI a close cannot finish its own job —
  # delete-to-resolve cannot dispose of the incident's R2 sentinel (it would
  # strand an object pointing at a CLOSED issue) and the recovery window cannot be
  # persisted (so the #3146 hysteresis would be silently bypassed and a flapping
  # condition would close on ONE reading). Defer the close to a CLI-present run:
  # leaving the incident OPEN is the truthful state when nothing could be
  # deduped, and it is what this run's terminal message claims.
  if [ "${AWS_CLI_MISSING:-0}" = "1" ]; then
    log "self-heal: leaving ${kind} unchanged — the aws CLI is missing, so a close could not delete its dedup sentinel or persist the recovery window (#12135); a CLI-present run resolves it"
    # rc 0 for the same `set -e` reason as file_alert's refusal above: a non-zero
    # return at any bare call site aborts the driver before the sweep. "Deferred" is
    # the intended outcome of this run, not a failure of it.
    return 0
  fi
  # #3127: refuse to clear a kind this driver has no evidence for. Without this
  # the driver's generic sweep-completed self-heal would close incidents the
  # driver never observed recovering.
  owner="$(kind_owner "$kind")"
  # #3127: authority is decided by the owner map ALONE. There is deliberately no
  # "but I opened it myself" exception — three review rounds found three ways a
  # self-asserted filed-by note went wrong, each letting a non-owner clear a
  # kind its probes never covered. A future call site for a watcher-owned kind
  # must therefore NOT be routed through resolve_global.
  if [ "$owner" != "driver" ] && [ "$owner" != "unspecified" ]; then
    log "self-heal: refusing to close ${kind} — it is owned by the ${owner}, whose probes cover its recovery condition"
    return 0
  fi
  # #2844: the platform incident is written under the canonical `_` spelling;
  # every platform call site passes `""` (never the literal "global", which is a
  # real subject's own key and a legacy READ alias).
  num="$(gh_find_open "$kind" "")"
  case "$num" in
    "$GH_SEARCH_FAILED_SENTINEL")
      # #3029 fail-closed: a failed search cannot tell "no incident" from
      # "cannot see incidents", so the target is unverifiable and closing is a
      # guess — the pre-#3029 fuzzy search closed whatever it returned (the
      # #2844 class). Close nothing; the next run retries. LOUD, never silent.
      fail "GitHub search failed for ${kind} — skipping resolve (target unverifiable, not guessing)$(gh_search_failure_detail); the next run retries"
      LOUD=1
      return 0 ;;
    ''|*[!0-9]*) return 0 ;;
  esac
  # #3146: recovery hysteresis. Every call here is ONE healthy observation of
  # the condition (`resolve_global` is only reached from a leg whose probe says
  # the condition cleared), so the incident's own sentinel carries the count of
  # CONSECUTIVE healthy observations and the close happens only once the
  # declared window is reached. Without it, a condition flapping at its
  # threshold produced an open/close pair per run.
  window="$(recovery_streak_for "$kind")"
  case "$window" in ''|*[!0-9]*) window=1 ;; esac
  if [ "$window" -gt 1 ]; then
    next_streak=$(( $(alert_streak_get "$kind" "") + 1 ))
    if [ "$next_streak" -lt "$window" ]; then
      if alert_streak_set "$kind" "" "$next_streak"; then
        log "self-heal: ${kind} healthy reading ${next_streak}/${window} — not resolving yet (a single healthy poll must not clear an incident; #3146)"
        return 0
      fi
      # The count could not be PERSISTED, so the window cannot be enforced for
      # this incident. Falling through to resolve is the pre-#3146 behaviour,
      # and it is the safe direction: refusing to resolve would let a transient
      # R2 write failure strand the incident OPEN forever, which is worse than
      # the flap the window suppresses.
      log "self-heal: ${kind} recovery window could NOT be persisted — leaving the window unenforced this run"
    fi
  fi
  if ! gh_close "$num" "$comment" "$kind" ""; then
    log "self-heal: could NOT close issue #${num} for ${kind} — it stays OPEN with its dedup object"
  fi
}
# ── the ride-along curl-outcome vocabulary (#4612) ──────────────────────────
# The two ride-along legs must not grow a private vocabulary each for the same
# fact, so how a curl outcome is NAMED is declared once, here, from curl's OWN
# exit status plus the body:
#   driver_timeout   curl rc 28 — the caller's own `-m` ceiling was hit
#   transport_error  any other non-zero rc — the exchange did not complete
#   empty_response   rc 0 with no body
#   http             rc 0 with a body (the HTTP code is then meaningful)
# The SWEEP leg (#5028) still keeps its own three-branch test (see the sweep
# shape classifier below) rather than calling this helper. That duplication used
# to be justified by a gap this driver has since closed: the sweep now expresses
# `transport_error` too, so it produces THREE of these four tokens with a
# near-verbatim copy of this body — #5114's gap is closed by that split. Nothing
# tracks de-duplicating the two (round 20 corrected this line, which cited
# #11119 — that issue is the held-lock arm's future-dated stamp, a different
# defect), so **change them together** until a de-dup is filed.
leg_shape() { # <curl_rc> <body> -> shape label on stdout
  if [ "${1:-99}" -eq 28 ]; then
    printf 'driver_timeout'
  elif [ "${1:-99}" -ne 0 ]; then
    printf 'transport_error'
  elif [ -z "${2:-}" ]; then
    printf 'empty_response'
  else
    printf 'http'
  fi
}

# Ride-along request (#4612) — the purge/reconcile legs' ONE curl call site.
# Pre-#4612 each leg ran curl inline as `-w '%{http_code}' … || echo '000'`: a
# `-m` timeout makes curl write its OWN `000` (with no trailing newline) and exit
# 28, so the `||` branch appended a SECOND `000` — the log read `HTTP 000000`, a
# server-error claim for a client-side give-up. The same timeout leaves the body
# empty, and `printf '' | jq -r '.status // "error"'` prints NOTHING and exits 0
# (the `//` default fires only for a PRESENT-but-null field), so the status read
# blank. #4612 makes these failures FILE, so the shape they publish must be TRUE;
# deriving it here keeps that fix in one place instead of one-per-leg.
#
# OUTPUT CONTRACT — the helper writes these GLOBALS (never `local`, so the caller
# sees them) and ALWAYS returns 0, so `set -e` can never abort the driver at a
# ride-along leg: curl's own non-zero status is captured into RIDE_RC (consumed
# by leg_shape), never propagated.
#   RIDE_CODE     the exact `-w` HTTP code, normalised to `000` when absent
#   RIDE_BODY     the response body ("" when none)
#   RIDE_RC       curl's OWN exit status
#   RIDE_ELAPSED  whole seconds the call took
#   RIDE_SHAPE    the leg_shape label for (RIDE_RC, RIDE_BODY)
ride_along_request() { # <timeout_s> <curl args…>
  local timeout_s="$1"; shift
  local resp start rc=0
  resp="$(mktemp)"
  start="$(date +%s)"
  # `|| rc=$?` captures curl's exit; NEVER `|| echo '000'`, which CONCATENATES
  # a second code onto curl's own write-out.
  RIDE_CODE="$(curl -sS -o "$resp" -w '%{http_code}' -m "$timeout_s" "$@" 2>/dev/null)" || rc=$?
  RIDE_ELAPSED=$(( $(date +%s) - start ))
  RIDE_BODY="$(cat "$resp" 2>/dev/null || true)"
  rm -f "$resp"
  RIDE_RC="$rc"
  # A failed transport can leave the write-out empty or non-numeric — normalize.
  case "$RIDE_CODE" in
    ''|*[!0-9]*) RIDE_CODE="000" ;;
  esac
  RIDE_SHAPE="$(leg_shape "$RIDE_RC" "$RIDE_BODY")"
  return 0
}

# ── #11154: durable ride-along skip tracking ────────────────────────────────
# The sweep-status guard in §4 skips BOTH the purge (erasure) and reconcile
# (revocation) ride-alongs on four statuses. A single transient skip is green
# (#10234), but a persistent streak must not stay silent. The consecutive-skip
# counter lives in ONE driver-owned R2 object beside the other `ops/` state
# (never under `ops/alerts/`, which is the incident dedup namespace), and the
# incident is filed only once the streak reaches RIDE_ALONG_MAX_SKIP_RUNS.
# Every read/write failure is loud and NEVER treated as a zero counter.
RIDE_ALONG_STATE_KEY="ops/ride-along-state.json"
RIDE_ALONG_MAX_SKIP_RUNS="${RIDE_ALONG_MAX_SKIP_RUNS:-6}"
case "$RIDE_ALONG_MAX_SKIP_RUNS" in
  ''|*[!0-9]*)
    log "WARNING: RIDE_ALONG_MAX_SKIP_RUNS='${RIDE_ALONG_MAX_SKIP_RUNS}' is not whole runs — using the 6 default"
    RIDE_ALONG_MAX_SKIP_RUNS=6
    ;;
esac
RIDE_ALONG_MAX_SKIP_RUNS="${RIDE_ALONG_MAX_SKIP_RUNS#"${RIDE_ALONG_MAX_SKIP_RUNS%%[!0]*}"}"
RIDE_ALONG_MAX_SKIP_RUNS="${RIDE_ALONG_MAX_SKIP_RUNS:-0}"
if [ "${#RIDE_ALONG_MAX_SKIP_RUNS}" -gt 3 ] \
   || [ "$RIDE_ALONG_MAX_SKIP_RUNS" -lt 1 ] || [ "$RIDE_ALONG_MAX_SKIP_RUNS" -gt 168 ]; then
  log "WARNING: RIDE_ALONG_MAX_SKIP_RUNS is outside 1-168 runs — using the 6 default"
  RIDE_ALONG_MAX_SKIP_RUNS=6
fi
ride_along_state_default() {
  printf '%s' '{"version":1,"consecutive_skips":0,"first_skipped_at":null,"last_skipped_at":null,"last_skip_status":null,"last_confirmed_at":null,"last_confirmed_purge_at":null,"last_confirmed_reconcile_at":null}'
}
ride_along_state_validate() { # body -> normalized JSON on stdout; rc 1 invalid
  printf '%s' "${1:-}" | jq -sce '
    if length != 1 then error("not exactly one JSON value")
    elif (.[0] | type) != "object" then error("not object")
    elif ((.[0].consecutive_skips // null) | type) != "number" then error("bad counter")
    elif ((.[0].consecutive_skips | floor) != .[0].consecutive_skips) then error("non-integer counter")
    elif .[0].consecutive_skips < 0 then error("negative counter")
    elif .[0].consecutive_skips > 1000000 then error("counter out of range")
    else .[0]
    end' 2>/dev/null
}
ride_along_state_read() { # -> normalized JSON; rc 0 ok, 1 ABSENT, 2 UNREADABLE
  local raw rc=0 norm
  raw="$(r2_get_state "$RIDE_ALONG_STATE_KEY")" || rc=$?
  if [ "$rc" = "1" ]; then return 1; fi
  if [ "$rc" != "0" ]; then
    fail "ride-along state ${RIDE_ALONG_STATE_KEY} could NOT be read (R2 get-object failed) — the skip count is UNKNOWN, not zero"
    return 2
  fi
  if ! norm="$(ride_along_state_validate "$raw")"; then
    fail "ride-along state ${RIDE_ALONG_STATE_KEY} is UNREADABLE/CORRUPT (not a valid skip-state object) — refusing to treat the skip count as zero"
    return 2
  fi
  printf '%s' "$norm"
  return 0
}
ride_along_state_write() { # json -> 0 persisted, 1 failed (loud)
  local json="$1" tmp out rc=0 cause
  tmp="$(mktemp)"
  printf '%s\n' "$json" > "$tmp"
  if ! out="$(aws s3api put-object --endpoint-url "$R2_ENDPOINT" --bucket "$R2_BUCKET" \
      --key "$RIDE_ALONG_STATE_KEY" --body "$tmp" 2>&1)"; then
    rc=1
  fi
  rm -f "$tmp"
  if [ "$rc" != "0" ]; then
    cause="$(redact_truncate "${out:-}" 200)"
    fail "ride-along state ${RIDE_ALONG_STATE_KEY} could NOT be written — the skip/success counter was not persisted (${cause:-no output})"
    return 1
  fi
  return 0
}
ride_along_record_skip() { # <sweep_status_safe>
  local status_safe="$1" raw rc=0 state now new count first last body
  if [ "${AWS_CLI_MISSING:-0}" = "1" ]; then
    log "ride-along SKIPPED (status=${status_safe}) — skip state UNKNOWN: the aws CLI is missing, so the consecutive-skip counter cannot be read or persisted (not treating it as 0); RIDE_ALONG_UNVERIFIED left unchanged"
    return 0
  fi
  raw="$(ride_along_state_read)" || rc=$?
  case "$rc" in
    1) state="$(ride_along_state_default)" ;;
    0) state="$raw" ;;
    *)
      LOUD=1
      log "ride-along skip state UNREADABLE — cannot increment the skip counter (NOT counted as zero; RIDE_ALONG_UNVERIFIED left unchanged and this run is RED)"
      return 0 ;;
  esac
  now="$(date -u +%FT%TZ)"
  if ! new="$(printf '%s' "$state" | jq -c --arg now "$now" --arg st "$status_safe" '
      .consecutive_skips = ((.consecutive_skips // 0) + 1)
      | .first_skipped_at = (.first_skipped_at // $now)
      | .last_skipped_at = $now
      | .last_skip_status = $st' 2>/dev/null)"; then
    fail "ride-along skip state could not be updated in memory"
    LOUD=1
    return 0
  fi
  count="$(printf '%s' "$new" | jq -r '.consecutive_skips')"
  case "$count" in
    ''|*[!0-9]*)
      fail "ride-along skip count '${count}' is not a whole number — refusing to compare a corrupt counter"
      LOUD=1
      return 0 ;;
  esac
  if ! ride_along_state_write "$new"; then
    LOUD=1
  fi
  log "ride-along SKIPPED (status=${status_safe}) — consecutive skipped runs: ${count} (threshold ${RIDE_ALONG_MAX_SKIP_RUNS})"
  if [ "$count" -ge "$RIDE_ALONG_MAX_SKIP_RUNS" ]; then
    first="$(redact_truncate "$(printf '%s' "$new" | jq -r '.first_skipped_at // "unknown"')" 64)"
    last="$(redact_truncate "$(printf '%s' "$new" | jq -r '.last_confirmed_at // "never recorded"')" 64)"
    body="the hourly purge (erasure) and reconcile (revocation) ride-alongs have been skipped for ${count} consecutive hourly run(s) — reason: erasure/revocation ride-alongs skipped. Sweep status on this run: ${status_safe}; the skip streak began at ${first}; latest skip at ${now}. Last confirmed both-legs success: ${last}. A green sweep run is NOT evidence that erasure or revocation ran. This incident stays open until both legs actually execute and succeed (purge HTTP 200 status=ok AND reconcile a completed 2xx); on that run the incident auto-resolves on the run's own leg evidence and the skip counter resets when the state object is readable and writable (with the aws CLI missing the close is deferred to a CLI-present run)."
    log "ride-along skip threshold reached (${count} >= ${RIDE_ALONG_MAX_SKIP_RUNS}) — filing/deduping RIDE_ALONG_UNVERIFIED (job red)"
    file_alert RIDE_ALONG_UNVERIFIED "[DR] RIDE_ALONG_UNVERIFIED — erasure/revocation ride-alongs skipped for ${count} runs" "$body" ""
  fi
}
ride_along_record_success() { # <purge_ok 0|1> <reconcile_ok 0|1>
  local purge_ok="$1" rec_ok="$2" raw rc=0 state now new both=0
  [ "$purge_ok" = "1" ] && [ "$rec_ok" = "1" ] && both=1
  if [ "${AWS_CLI_MISSING:-0}" = "1" ]; then
    if [ "$both" = "1" ]; then
      log "ride-along succeeded but its success state could NOT be persisted — the aws CLI is missing; skip counter NOT reset and RIDE_ALONG_UNVERIFIED left unchanged (the CLI-missing arm reds this run)"
    else
      log "ride-along did not fully succeed (purge_ok=${purge_ok} reconcile_ok=${rec_ok}) and the aws CLI is missing — the skip counter and RIDE_ALONG_UNVERIFIED are left unchanged (the CLI-missing arm reds this run)"
    fi
    return 0
  fi
  raw="$(ride_along_state_read)" || rc=$?
  case "$rc" in
    1) state="$(ride_along_state_default)" ;;
    0) state="$raw" ;;
    *)
      LOUD=1
      if [ "$both" = "1" ]; then
        log "ride-along succeeded but its state is UNREADABLE — NOT resetting the counter to 0 over an unreadable state; resolving on this run's own leg evidence instead"
        resolve_global RIDE_ALONG_UNVERIFIED "Resolved — both ride-along legs executed and succeeded (purge HTTP 200 status=ok; reconcile completed 2xx); the skip state was unreadable so its counter was not rewritten."
      else
        log "ride-along did not fully succeed (purge_ok=${purge_ok} reconcile_ok=${rec_ok}) and its state is UNREADABLE — NOT resetting the skip counter over an unreadable state; RIDE_ALONG_UNVERIFIED left unchanged"
      fi
      return 0 ;;
  esac
  now="$(date -u +%FT%TZ)"
  if [ "$both" != "1" ]; then
    # The legs were NOT skipped on this run (the skip arm is the other branch),
    # so the consecutive-SKIP streak is broken; the incident stays open because
    # a partial run gathered no erasure+revocation evidence (#4612).
    if ! new="$(printf '%s' "$state" | jq -c '
        .consecutive_skips = 0
        | .first_skipped_at = null' 2>/dev/null)"; then
      fail "ride-along state could not be updated in memory"
      LOUD=1
      return 0
    fi
    if ride_along_state_write "$new"; then
      log "ride-along did not fully succeed (purge_ok=${purge_ok} reconcile_ok=${rec_ok}) — the run was not a skip so the skip streak is broken (counter reset); RIDE_ALONG_UNVERIFIED left unchanged (a partial/unconfirmed run is not erasure+revocation evidence)"
    else
      LOUD=1
      log "ride-along did not fully succeed (purge_ok=${purge_ok} reconcile_ok=${rec_ok}) — the run was not a skip so the skip streak should be broken, but the state could NOT be persisted (counter NOT reset); RIDE_ALONG_UNVERIFIED left unchanged"
    fi
    return 0
  fi
  if ! new="$(printf '%s' "$state" | jq -c --arg now "$now" '
      .consecutive_skips = 0
      | .first_skipped_at = null
      | .last_confirmed_at = $now
      | .last_confirmed_purge_at = $now
      | .last_confirmed_reconcile_at = $now' 2>/dev/null)"; then
    fail "ride-along state could not be updated in memory"
    LOUD=1
    resolve_global RIDE_ALONG_UNVERIFIED "Resolved — both ride-along legs executed and succeeded (purge HTTP 200 status=ok; reconcile completed 2xx)."
    return 0
  fi
  if ride_along_state_write "$new"; then
    log "ride-along confirmed — both legs executed and succeeded; skip counter reset; last confirmed run ${now}"
    resolve_global RIDE_ALONG_UNVERIFIED "Resolved — both ride-along legs executed and succeeded (purge HTTP 200 status=ok; reconcile completed 2xx); the skip counter was reset at ${now}."
  else
    LOUD=1
    log "ride-along confirmed — both legs executed and succeeded, but the skip state could NOT be persisted; the counter was NOT reset — resolving RIDE_ALONG_UNVERIFIED on this run's own leg evidence"
    resolve_global RIDE_ALONG_UNVERIFIED "Resolved — both ride-along legs executed and succeeded (purge HTTP 200 status=ok; reconcile completed 2xx); the skip state could not be persisted so its counter was not reset."
  fi
}
telegram() { # text
  [ -n "${TELEGRAM_BOT_TOKEN:-}" ] && [ -n "${TELEGRAM_CHAT_ID:-}" ] \
    && curl -sS "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
      --data-urlencode "chat_id=${TELEGRAM_CHAT_ID}" --data-urlencode "text=$1" >/dev/null 2>&1 || true
}
# Create ONE issue, status-checked, and return its number ("" when UNFILED).
# This is the SINGLE create call both file_alert branches used to duplicate
# (#3907 review P2): the pre-fix bare `curl … | jq -r '.number // empty'`
# conflated an HTTP failure with "no number", so a 403/5xx filed nothing while
# `finish()` claimed "an incident was filed".
gh_create_issue() { # <title> <body> -> issue number on stdout, "" when UNFILED
  local title="$1" body="$2" resp n
  if ! resp="$(gh_request POST "/repos/${REPO}/issues" \
      -d "$(jq -nc --arg t "$title" --arg b "$body" '{title:$t, body:$b, labels:["dr:backup"]}')")"; then
    fail "GitHub issue CREATE failed (HTTP error) — the '${title}' finding is UNFILED; the dedup object is kept so the next run re-files it"
    printf ''
    return 0
  fi
  n="$(printf '%s' "$resp" | jq -r '.number // empty' 2>/dev/null || true)"
  if [ -z "$n" ]; then
    fail "GitHub issue CREATE answered 2xx without an issue number — treating the finding as UNFILED"
  else
    # #15132: publish the new OPEN issue into this run's snapshot so a later
    # lookup cannot miss the issue this run just filed.
    gh_snapshot_add_issue "$n" "$title"
  fi
  printf '%s' "$n"
}
file_alert() { # kind title body dedup_id
  local kind="$1" title="$2" body="$3" id="$4" num="" tmp="" issue_num="" key="" filed=0 rc=0 _ost=0
  LOUD=1
  # #12135: the dedup object is created with `aws s3api put-object`. Without the
  # CLI this used to reach r2_put_once, fail there, and report "conditional write
  # rejected … aws: command not found" — a message that names the WRONG fault and
  # sends the operator after Cloudflare/IfNoneMatch. Refuse HERE, in the dependency's
  # own words, and never attempt a search-only dedup (the #3032 rule: a dedup that
  # cannot be verified must not degrade to a title search).
  # ⛔ "The condition is real" (review P2) was a universal claim that one call site
  # cannot support: the SWEEP_OFF_STALE "pool unverifiable" arm fires precisely
  # because the pool could NOT be measured, and its own body says freshness "cannot
  # be established" — so the notice would have asserted a stale pool this run never
  # listed. Name the DETECTION instead; every caller logs what it measured
  # immediately before this refusal, so the sentence is true at every kind.
  if [ "${AWS_CLI_MISSING:-0}" = "1" ]; then
    fail "${kind} DETECTED but NOT FILED — the dedup object needs the aws CLI, which is missing on this runner (#12135). The finding logged above is what this run measured; this run is RED, and no incident can be filed or resolved until the CLI is installed."
    # ⛔ rc MUST be 0 even though nothing was filed: every call site is a BARE command
    # under `set -euo pipefail`, so returning non-zero here would abort the driver at
    # the first alert and lose the hour's sweep — the one thing this branch exists to
    # preserve (measured at this head: `return 1` here reds 19 case-118 assertions,
    # including "the SWEEP still ran", and nothing outside case 118). This is NOT the
    # alert_streak_set contract, whose callers test its rc; do not "normalize" the two.
    return 0
  fi
  tmp="$(mktemp)"
  key="$(alert_key "$kind" "$id")"
  # #2844: another writer (the server-side AlertStore, or this driver pre-#2844)
  # may already hold this incident under a DIFFERENT spelling. Consult every
  # spelling BEFORE creating ours, or one condition gets two create-once points
  # and each writer files its own issue.
  local _k alias_num="" _body="" _bsubj=""
  while IFS= read -r _k; do
    if [ "$_k" = "$key" ]; then continue; fi
    _body="$(r2_get "$_k")"
    # An empty read cannot yield an issue number to adopt and nothing may be
    # assumed about it — skip rather than claim it (#3402).
    if [ -z "$_body" ]; then continue; fi
    # #3402: the body decides WHOSE object it is, with the same three outcomes
    # every other caller uses. FOREIGN is never adopted (a real subject called
    # `global`/`_` lives at the platform spelling, and adopting it would silence
    # that team's filing); UNATTRIBUTABLE claims nothing, so it is not adopted
    # AND not reported as a claimant — naming a phantom second incident for a
    # corrupt object sends triage after the wrong thing.
    object_owner_state "${id:-}" "$_body" && _ost=0 || _ost=$?
    if [ "$_ost" = "1" ]; then
      log "dedup: ${kind} not adopting ${_k} — its sentinel names ANOTHER incident (#3402)"
      continue
    fi
    if [ "$_ost" = "2" ]; then
      log "dedup: ${kind} not adopting ${_k} — its body could not be attributed to any incident (#3402)"
      continue
    fi
    alias_num="$(printf '%s' "$_body" | jq -r '.issue_number // empty' 2>/dev/null || true)"
    if [ -n "$alias_num" ] && [ -z "${alias_num//[0-9]/}" ] && gh_issue_open "$alias_num"; then
      log "dedup: ${kind} already tracked by open issue #${alias_num} (alias ${_k}) — no-op"
      # #3146: this is the driver's choke point for "the condition is still
      # true" — an adoption means the incident is STILL unhealthy, so any
      # accumulated recovery count is reset. Without it, alternating readings
      # would accumulate into a clear that was never consecutive.
      alert_streak_set "$kind" "$id" 0 || true
      gh_record_occurrence "$alias_num" "$kind" "$id"
      rm -f "$tmp"
      return 0
    fi
  done < <(alert_keys_all "$kind" "$id")
  # #3402: `team_id` is stamped with the id the object is written FOR — empty for
  # the platform, which is every call site today — so "names no subject" means
  # "the platform's object" rather than "any object the driver wrote", and a
  # REAL subject named `global`/`_` is distinguishable from the platform incident
  # it shares a key with. It is stamped even on an empty-subject write because the
  # field must always be AUTHORITATIVE: a reserved-name subject's escaped key that
  # carried `team_id:""` would be owned by nobody and churn between spellings.
  printf '{"kind":"%s","issue_number":null,"filed_at":"%s","team_id":"%s"}' "$kind" "$(date -u +%FT%TZ)" "${id:-}" > "$tmp"
  # #3032: three outcomes, not two — 0 created, 1 already exists (the 412
  # race), 2 dedup UNRESOLVED (unsupported conditional write + no provable
  # object). Only 0/1 may proceed; 2 must never reach the search-only path.
  #
  # #3402: take the create-once point on the first spelling this incident OWNS —
  # created here, or an existing object whose BODY is this incident's
  # (`object_owner_state`). The canonical spelling can hold a DIFFERENT incident's
  # sentinel (a real subject named `_`/`global` wrote the platform's own key
  # before the escape existed); adopting that would never file this incident, and
  # backfilling would overwrite the other one. The platform has two spellings, so
  # the next one is normally free.
  rc=2
  _done=""
  _foreign=""
  _unreadable=""
  for _cand in $(alert_keys_all "$kind" "$id"); do
    if r2_put_once "$_cand" "$tmp"; then
      rc=0
      key="$_cand"
      _done=1
      break
    else
      rc=$?
    fi
    if [ "$rc" = "2" ]; then _done=1; break; fi
    _body="$(r2_get_state "$_cand")" && _st=0 || _st=$?
    if [ "$_st" = "2" ]; then
      # `r2_put_once` said the object EXISTS and the READ failed, so its body
      # (and therefore whose sentinel it is) is unknown. Adopting or overwriting
      # it would take another incident's only dedup point — try the next
      # spelling instead, exactly as `gh_close` does before a delete.
      log "dedup: ${kind} spelling ${_cand} exists but its body could not be read (#3402) — leaving it and trying this incident's next spelling"
      _unreadable=1
      rc=2
      continue
    fi
    if [ "$_st" = "0" ]; then
      object_owner_state "${id:-}" "$_body" && _ost=0 || _ost=$?
      if [ "$_ost" = "1" ]; then
        log "dedup: ${kind} spelling ${_cand} holds ANOTHER incident's sentinel (#3402) — trying this incident's next spelling"
        _foreign=1
        rc=2
        continue
      fi
      # OWNED (0) or UNATTRIBUTABLE (2): take the create-once point here.
      # The store takes the unattributable case too (`_read_json` folds it to
      # `{}` and the create path treats that as nothing), so a body the driver
      # cannot parse must never be reported as another incident's — that
      # refusal would defer this incident's filing forever, hourly, on garbage.
    fi
    # Nothing there (the 412 winner vanished: `_st` = 1), an empty body, or this
    # incident's own sentinel — take the create-once point here.
    key="$_cand"
    _done=1
    break
  done
  if [ -z "$_done" ] && [ "$rc" = "2" ] && { [ -n "$_foreign" ] || [ -n "$_unreadable" ]; }; then
    # Every spelling is unusable. There is no honest create-once point left, and
    # adopting (or overwriting) one is exactly the corruption this guard
    # prevents — refuse LOUDLY instead, naming the reason that was OBSERVED: a
    # failed read is NOT evidence of a foreign writer, and diagnosing an R2 read
    # fault as "another incident holds the key" sends the operator to the wrong
    # surface.
    if [ -n "$_unreadable" ]; then
      fail "dedup: could not establish a dedup point for ${kind}/${id:-_} — a spelling exists but its body could not be read (#3402); refusing to adopt or overwrite what was not proven ours; filing DEFERRED"
    else
      fail "dedup: every spelling of ${kind}/${id:-_} is occupied by ANOTHER incident's sentinel (#3402) — refusing to adopt or overwrite it; filing DEFERRED"
    fi
    LOUD=1
    rm -f "$tmp"
    return 0
  fi
  if [ "$rc" = "2" ]; then
    fail "dedup unresolved for ${kind}/${id:-_} — refusing to continue on search-only dedup"
    LOUD=1
    rm -f "$tmp"
    return 0
  fi
  if [ "$rc" = "0" ]; then
    num="$(gh_find_open "$kind" "$id")"
    if [ "$num" = "$GH_SEARCH_FAILED_SENTINEL" ]; then
      # #3029 fail-closed (#2706 direction): the create succeeded but the search
      # could not run, so whether an issue for this incident already exists is
      # UNKNOWN. A failed search must never read as "no incident" — filing now
      # could duplicate the open issue. The placeholder object stays with
      # issue_number:null, so the next run's 412 branch retries. LOUD, never
      # silent. The create-once object above is already written.
      num=""
      fail "dedup: the issue search FAILED for ${kind}/${id:-_} — refusing to file a possible duplicate; filing DEFERRED (a failed search is not 'no incident')$(gh_search_failure_detail); the dedup object remains for the next run"
      LOUD=1
    elif [ -z "$num" ]; then
      num="$(gh_create_issue "$title" "$body")"
      [ -n "$num" ] && filed=1
    fi
    if [ -n "$num" ]; then
      # Review F7 (coherence): backfill the AUTHORITATIVE R2 object with the
      # issue number here too. Without it the object keeps issue_number=null
      # until the next run, so a transient empty GitHub search in that window
      # would create a duplicate (the 412 object-trust path cannot help).
      # Provenance is claimed ONLY when this driver created the issue (#3127),
      # never when adopting one — stamping an ADOPTED issue as driver-filed is
      # the exact defect the store fixed in Python. The `writer` field is
      # DIAGNOSTIC ONLY: resolution authority is decided by KIND_OWNERS ALONE,
      # here (`resolve_global`) and in the store (`resolve_incident`), never by
      # this field — there is deliberately no provenance exception.
      # #3402: `team_id` names the id this object is written for — see the
      # create-once write above.
      _w=""; [ "$filed" = "1" ] && _w=',"writer":"driver"'
      printf '{"kind":"%s","issue_number":%s,"filed_at":"%s"%s,"team_id":"%s"}' "$kind" "$num" "$(date -u +%FT%TZ)" "$_w" "${id:-}" > "$tmp"
      aws s3api put-object --endpoint-url "$R2_ENDPOINT" --bucket "$R2_BUCKET" \
        --key "$key" --body "$tmp" >/dev/null 2>&1 || true
      telegram "🚨 DR alert: ${kind} — issue #${num}"
    fi
  else
    # 412 — the object exists, so a prior creator won the create-once race.
    # Read it: the object is the AUTHORITATIVE dedup state, and a GH search
    # alone can lag or transiently return [] (which would duplicate the
    # issue). Two shapes reach here:
    #   (a) the winner created the object but died before backfilling an issue
    #       number (create-then-die — review P2-3);
    #   (b) a RESOLVED incident is recurring — the dedup object outlived the
    #       closed issue, and its stale issue_number would otherwise swallow
    #       the recurrence silently (the #2796 class: a condition that pages
    #       once must page again after it recurs).
    # If the recorded issue is still OPEN this incident is already tracked —
    # stop. Otherwise adopt an OPEN issue for this (kind, subject) if one
    # exists, else become the filer, then backfill our issue_number.
    issue_num="$(printf '%s' "$(r2_get "$key")" | jq -r '.issue_number // empty' 2>/dev/null || true)"
    if [ -n "$issue_num" ] && [ -z "${issue_num//[0-9]/}" ] && gh_issue_open "$issue_num"; then
      log "dedup: ${kind}/${id:-_} already tracked by open issue #${issue_num} — no-op"
      # #3146: the same still-unhealthy reset as the alias adoption above.
      alert_streak_set "$kind" "$id" 0 || true
      gh_record_occurrence "$issue_num" "$kind" "$id"
      rm -f "$tmp"
      return 0
    fi
    num="$(gh_find_open "$kind" "$id")"
    if [ "$num" = "$GH_SEARCH_FAILED_SENTINEL" ]; then
      # Same refusal as the create-once branch above: a failed search must never
      # become a duplicate issue; the dedup object is kept for the next run.
      num=""
      fail "dedup: the issue search FAILED for ${kind}/${id:-_} — refusing to file a possible duplicate; filing DEFERRED (412 branch)$(gh_search_failure_detail); the dedup object is kept for the next run"
      LOUD=1
    elif [ -z "$num" ]; then
      num="$(gh_create_issue "$title" "$body")"
      [ -n "$num" ] && filed=1
    fi
    if [ -n "$num" ]; then
      _w=""; [ "$filed" = "1" ] && _w=',"writer":"driver"'
      printf '{"kind":"%s","issue_number":%s,"filed_at":"%s"%s,"team_id":"%s"}' "$kind" "$num" "$(date -u +%FT%TZ)" "$_w" "${id:-}" > "$tmp"
      aws s3api put-object --endpoint-url "$R2_ENDPOINT" --bucket "$R2_BUCKET" \
        --key "$key" --body "$tmp" >/dev/null 2>&1 || true
      telegram "🚨 DR alert: ${kind} — issue #${num}"
    fi
  fi
  rm -f "$tmp"
}

# #4994 → #3146: the pooled pool-stale incident's recovery threshold is now the
# GENERIC per-kind window (`recovery_streak_for POOL_STALE`, declared in
# tortoise/incident_kinds.py), not a bespoke block: a single fresh reading must
# not clear an incident filed from a whole-pool measurement that can flap at the
# freshness boundary. The count is carried ON the incident's own dedup object
# (`healthy_streak`, a field beside `issue_number`), so it is created with the
# incident and deleted with it by `gh_close`/delete-to-resolve — a separate state
# object could be stranded and would then immediately clear a freshly re-filed
# recurrence. `BACKUP_POOL_RESOLVE_STREAK` survives as this kind's env override.

# ── 0. aws preflight + DIRECT R2 freshness (the app-down/crash-loop leg) ─────
# A failed listing is NEVER confirmed-empty (no STALE/NEVER from a failed
# read); a broken R2 auth preflight files R2_DOWN loudly (review P3).
# #3147: the two R2 failure tiers are now two kinds with two owners. The
# head-bucket preflight failing is the REACHABILITY tier (`R2_DOWN`, owned by
# the WATCHER — whose own R2 read is a reachability probe, so it can clear it);
# a preflight that PASSES while a listing fails is the LISTING tier
# (`R2_UNLISTABLE`, driver-owned — the whole-pool measurement is the evidence
# and the driver is the only surface that makes it). The kinds are mutually
# exclusive per run: the listing legs only run when R2_OK=1.
R2_OK=1
# #2796: pool-level signals retained from the app-independent leg and consumed
# by the kill-switch classifier (off-while-stale) and the no-coverage check
# (enabled but 0 teams backed up) below.
POOL_STALE=0        # a team's newest default archive is older than DRIVER_DOWN_MIN
POOL_UNPARSEABLE=0  # a team's newest-archive timestamp could not be parsed (no healthy reading)
UNPARSEABLE_TEAMS="" # the tenants that hit it, for the pooled body (#4994)
UNPARSEABLE_COUNT=0  # how many did, for the title
R2_TEAM_COUNT=0     # team prefixes present under backups/
# #4994: the direct-R2 leg's PER-TEAM staleness is accumulated here instead of
# being filed as one `[DR] STALE` per tenant. One systemic pool fault therefore
# becomes ONE driver-owned, subject-less POOL_STALE incident naming the N
# tenants (filed after the loop), not N issues. Per-tenant `STALE` stays the
# watcher's: it resolves per ORG in-process, so a per-tenant incident filed by
# the driver — which has no per-org probe — would strand open forever.
STALE_TEAM_COUNT=0  # measured stale (> STALE_MIN) default archives this run
STALE_TEAMS=""     # the same teams, one `- <org> — <age>m` line each
# #14981: the freshness accounting is scoped to the DR-COVERED pool, and this
# is the evidence for it. The sweep only ever archives orgs the eligibility
# gate selects (`enumerate_eligible_orgs`: tier != 'free' AND backup_enabled —
# #655/#3658), so a `backups/<org>/` prefix that outlives an org's eligibility
# is never written again: its archive ages for ever BY DESIGN. Counting those
# as DR failures made the pool permanently unfresh — measured 2026-12-02, 77
# declared stale against 28 eligible orgs in the same run, so the incident
# could never reach a `POOL_MEASURED_FRESH` reading and `resolve_global`'s
# recovery window was INERT (never able to fire, while appearing to protect
# the pool). Same defect class as #3658, one leg over: there it was
# NEVER_BACKED_UP over the whole org census, here it is POOL_STALE.
#
# The population is read from /status `per_team`, whose `not_eligible` label
# IS that gate (#3658 made the watcher classify the non-eligible tail instead
# of alerting on it). Nothing is inferred: no label ⇒ no scoping. That is the
# fail-open-toward-alerting direction #3658 chose — an unconfirmed eligibility
# read measures the WHOLE pool, which can only over-alert, never silence.
NOT_ELIGIBLE_IDS="" # newline-delimited org ids outside the sweep's eligible set
SCOPED_OUT_COUNT=0   # pools measured but NOT asserted (not DR-covered, #14981)
# #15104 (Decision 1B): the DEPARTED population — an R2 prefix whose org has no
# row in a CERTIFIED control-plane census (the watcher labels it `departed`).
# The sweep only ever archives orgs it enumerates, so nothing will write such a
# prefix again and its archive age grows for ever BY CONSTRUCTION. Measured
# 2026-12-04: 63 of 94 prefixes were of this class — 82% of the 77 the leg was
# asserting stale, which is why POOL_MEASURED_FRESH was unreachable and the
# recovery window was INERT. It is NOT the same class as `not_eligible` (#14981):
# the cause is a deleted org, not an eligibility gate, so it gets its own count,
# its own sentence and its own log line — a triager sent to "check the tier
# filter" for a deleted org is being sent to the wrong system.
#
# Fail-open, like every other label here — and the rule is EXACTLY this, because
# an earlier version of this comment overstated it:
#   * a degraded/unconfirmed/empty/foreign census CREATES no departure, so every
#     prefix this poll can SEE keeps its asserted label;
#   * a degraded read CARRIES a departure already certified on an earlier poll
#     (the watcher keeps that memory itself, `_last_departed`), so the exclusion
#     can still apply. That asymmetry is deliberate: a departure is a
#     control-plane fact, and an unreadable read is not evidence that revokes it,
#     while re-deriving ages across a blip would file a per-tenant STALE for the
#     whole cohort and close it again on the next certified poll.
# What this list therefore never does is name an org whose departure was never
# certified, and the driver discloses the population it excludes either way.
DEPARTED_IDS=""      # newline-delimited org ids with no control-plane row
DEPARTED_OUT_COUNT=0 # pools measured but NOT asserted (departed org, #15104)

# #2796 (review P1): `aws --output text` renders a LIST as ONE tab-separated
# line, so a bare `while read` measured only the LAST team. Split on tabs first
# (process substitution keeps the current shell, so the counters propagate).
# #2796 (review R5): a FAILED listing is UNKNOWN, not empty. Without this flag
# an R2 read that lacks ListObjects (or a transient failure) would look like
# "pool empty" — suppressing SWEEP_NO_COVERAGE and reporting a stale pool as
# fresh. R2_LIST_OK stays 1 only when the top-level AND every per-team listing
# succeeded (the whole pool is genuinely measured).
R2_LIST_OK=0

# org_in_scope <org_id>: 0 when the org is a DR target (or the scope is
# unknown), 1 when /status declared it outside the sweep's eligible set. A
# `case` on a delimited string, not `grep`: this runs once per R2 prefix and
# must not depend on the caller's PATH (`set -e` would kill the run on the
# usual `grep -q` … `|| true` miss-shape too).
org_in_scope() { # <org_id>
  [ -n "$NOT_ELIGIBLE_IDS" ] || return 0
  case $'\n'"$NOT_ELIGIBLE_IDS"$'\n' in
    *$'\n'"$1"$'\n'*) return 1 ;;
  esac
  return 0
}

# org_departed <org_id>: 0 when the org has NO control-plane row (the watcher's
# `departed` label — CREATED only by a certified census, and CARRIED through a
# blind one, see DEPARTED_IDS), 1 otherwise. Same
# `case` shape as `org_in_scope`, one class over (#15104).
org_departed() { # <org_id>
  [ -n "$DEPARTED_IDS" ] || return 1
  case $'\n'"$DEPARTED_IDS"$'\n' in
    *$'\n'"$1"$'\n'*) return 0 ;;
  esac
  return 1
}

# ── 0a-scope. WHICH POOL the direct leg asserts freshness over (#14981) ─────
# Best-effort and deliberately non-fatal: this probe decides a POPULATION, not
# an outcome, so a failure here must never cost the run (the same rule as the
# AWS-CLI install step in the workflow). An empty/failed read leaves the scope
# UNKNOWN and the leg measures every prefix, exactly as before #14981.
#
# Why a second GET even though section 1 fetches /status: section 1 runs AFTER
# this leg and its APP_DOWN arm `finish`es, so the direct leg's whole point —
# "the only signal that covers an app-down crash-loop" — requires this leg to
# complete before any app verdict is taken. Reordering the two would file no
# POOL_STALE at all on an app-down run, which is the one run it exists for.
# The payload is also NOT reused by section 1: an app that died between the two
# reads must still file APP_DOWN, and a cached body would hide exactly that.
SCOPE_TRUSTED=0
SCOPE_REASON=""
# Set by the id-shape filter below. 0 means "no `not_eligible` key was
# REFUSED"; a positive count is published on the verdict line, because a
# silently-dropped key makes the printed population short of the payload.
SCOPE_REFUSED_COUNT=0
# #15104: same, for the `departed` keys (see DEPARTED_IDS below).
DEPARTED_REFUSED_COUNT=0
# #15104: was the departed population CERTIFIED by this poll, or CARRIED from an
# earlier certified one because this poll's census was blind? Published by the
# app (`/status` → `watcher.departed_carried`, the same seam as
# `eligible_degraded`). A carried population can be hours old, so the disclosure
# must not call it CONFIRMED — the driver used to, and that was a claim it could
# not make. Absent field (an app that predates the publish) reads as NOT carried,
# i.e. the pre-#15104 behaviour: the label is what the app said, and the driver
# says which population it is excluding.
DEPARTED_CARRIED=0
if [ "$SIMULATE_APP_DOWN" = "true" ]; then
  SCOPE_REASON="simulate_app_down"
else
  SCOPE_STATUS="$(curl -sS -m 20 -H "Authorization: Bearer $KEY" \
    "${API}/v1/internal/backups/status" 2>/dev/null || true)"
  if [ -z "$SCOPE_STATUS" ]; then
    SCOPE_REASON="/status unreadable this run"
  elif ! printf '%s' "$SCOPE_STATUS" | jq -e '(.per_team|type)=="object"' >/dev/null 2>&1; then
    SCOPE_REASON="no per_team object in /status"
  elif ! printf '%s' "$SCOPE_STATUS" | jq -e '(.unknown as $u | $u == null or $u == false)' >/dev/null 2>&1; then
    # #14981 review P3 (round 9): the producer publishes `unknown: true` when the
    # last poll produced NO classification at all (`backup_watcher` writes
    # `{"unknown": True, "r2_ok": False}` and still completes the poll, so the
    # heartbeat — and therefore every liveness clause below — reads healthy).
    # That payload carries `per_team: {}` (`hosted_api.py` defaults it), so
    # without this clause the gate reports "CONFIRMED — 0 org(s) outside the
    # sweep's eligible set", i.e. a VERIFIED claim about a classification this
    # run never read. The direction is fail-open either way (nothing is excluded,
    # the whole pool is asserted); this arm is disclosure, exactly like the
    # `SCOPE_TRUSTED` derive-first fix below.
    # #14981 review P3 (round 10): the clause was `(.unknown // false) != true`,
    # which is the PRE-hardening form this file already replaced one arm below.
    # `//` only substitutes on null/false, so `{"unknown":1}`, `{"unknown":"true"}`
    # and `{"unknown":"yes"}` all compare `!= true` as TRUE (jq compares types,
    # not truthiness) and were read as a CONFIRMED classification — the exact
    # silencing shape the arm exists to refuse, one token away from the sibling.
    # Measured on jq-1.7. The form now matches the `eligible_degraded` clause:
    # only ABSENT/null or exactly `false` is trusted.
    SCOPE_REASON="the watcher published no classification this poll (/status unknown is true or not exactly false)"
  elif printf '%s' "$SCOPE_STATUS" | jq -e \
      '((.watcher.age_minutes|type) == "number") and ((.watcher.age_minutes|floor) < -5)' >/dev/null 2>&1; then
    # #14981 review P3 (round 11): a NEGATIVE age is a heartbeat STAMPED IN THE
    # FUTURE, and it must not read as freshness. `hosted_api.py` derives the age as
    # `now - last_poll_at`, so clock skew between instances, a restored snapshot or
    # a corrupted heartbeat object yields a large negative number — and without a
    # floor `-4200000000 <= 30` is TRUE, so a dead watcher's frozen `not_eligible`
    # labels would be trusted indefinitely. The 5-minute tolerance mirrors the
    # 300 s skew grace the driver already applies to a future-dated `last_sweep_at`;
    # more than that is corruption, not skew. This is a POSITIVE test (`< -5`) so an
    # absent or non-numeric age does not land here — it falls to the liveness arm
    # below, which names its own reason. §2 applies the same floor, so one stamp
    # still gives one verdict on both legs.
    SCOPE_REASON="watcher age is negative (a heartbeat stamped in the future — clock skew or corruption), so its classification cannot be called live"
  elif ! printf '%s' "$SCOPE_STATUS" | jq -e --argjson max "$WATCHER_STALE_MIN" \
      '(.watcher.running == true) and ((.watcher.age_minutes|type) == "number")
       and ((.watcher.age_minutes|floor) <= $max)' >/dev/null 2>&1; then
    # #14981 review P1: /status serves `per_team` from the watcher's LAST poll
    # with no liveness check (hosted_api.py:51897/51985), so a dead thread keeps
    # republishing a frozen classification for ever — and a frozen
    # `not_eligible` would silently UN-ASSERT a paying org on the one leg that
    # is supposed to survive an app fault. Trust the labels only when the
    # producer is demonstrably alive AND recent; otherwise fail open.
    # #14981 review P3 (round 9): `|floor` is NOT cosmetic — §2 compared the SAME
    # bound after TRUNCATING the float (`${WATCHER_AGE%.*}`), so the raw compare
    # here gave §2 an effective threshold of 31 against this one's 30 and the two
    # legs published opposite verdicts for any age in (30, 31): this gate said
    # UNKNOWN while §2 filed no WATCHER_DOWN. Flooring here makes ONE bound give
    # ONE verdict at every value (integer minutes are the documented granule).
    # ⛔ §2 now applies the same `|floor` (`WATCHER_AGE_FLOOR`), so the two legs
    # are one test at every value the SHELL can compare — including the
    # fractional band on the NEGATIVE side, where truncation toward zero used to
    # make §2 silent while this gate refused (#14981 review round 14, F2).
    # NOT a universal over every possible number (#14981 review rounds 15-17):
    # the legs agree until the value stops fitting what `[` can COMPARE, and past
    # that §2 errors behind its `2>/dev/null` and goes silent while this gate's
    # jq comparison still refuses. What decides it is the RENDERED FORM, not a
    # magnitude: `[` can compare the string iff it is plain decimal and fits an
    # int64. jq switches to exponential for values where it chooses to — it never
    # does so below `1e16`, but ABOVE that it is value-dependent (`1e16` renders
    # `1e+16` while `1.2e16` renders `12000000000000000`), and a plain 19-20 digit
    # rendering above 2^63 is unparseable too. So do not predict the boundary from
    # the exponent, or from a digit count — read what jq printed.
    # Measured rows on this tree, one value each, this driver's own expressions
    # (`jq -r '.watcher.age_minutes|floor|tostring'`, then `[ "$v" -gt 30 ]` vs
    # this gate's jq compare):
    #   9007199254740994 (2^53+2) -> plain  -> §2 FILES  §1 refuses  (AGREE)
    #   1e15                     -> plain  -> §2 FILES  §1 refuses  (AGREE)
    #   1.2e16                   -> plain  -> §2 FILES  §1 refuses  (AGREE)
    #   1e16                     -> 1e+16  -> §2 SILENT §1 refuses  (DIVERGE)
    #   9.999e18 (plain, > 2^63) -> plain  -> §2 SILENT §1 refuses  (DIVERGE)
    #   1e19                     -> 1e+19  -> §2 SILENT §1 refuses  (DIVERGE)
    # ⛔ 2^53 is NOT this boundary — it is the float-precision limit, and both
    # legs still agree clear across it (2^53, 2^54, 2^56, 2^60 all agree). Three
    # earlier versions of this note said `2^53`, then "from `1e16` on", then "a
    # 19-20 digit integer, which jq renders plainly"; each was falsified by
    # measurement in the next cycle (rounds 16-17, R1), because each tried to NAME
    # the boundary instead of naming the TEST. This version names the test.
    # The band is unreachable from a real clock (the age is `now - last_poll_at`),
    # it is PRE-EXISTING (the truncation mutant diverges inside the same band),
    # and it fails OPEN — the direction this gate is allowed to fail inside.
    SCOPE_REASON="watcher not demonstrably live (running/age_minutes > ${WATCHER_STALE_MIN}m) — its classification may be a frozen snapshot"
  elif ! printf '%s' "$SCOPE_STATUS" | jq -e '(.watcher.eligible_degraded as $d | $d == null or $d == false)' >/dev/null 2>&1; then
    # #14984 (raised by PR #14985's review): a DEGRADED eligibility poll
    # classifies from the producer's last-known-good set
    # (`backup_watcher._eligible_set` catches every exception and returns
    # `_known_eligible`), not from this poll's census — and it still COMPLETES,
    # so `running` and `age_minutes` look perfectly healthy and every liveness
    # arm above passes. An org that became eligible inside that window is
    # labelled `not_eligible` and this leg would silently un-assert it, which is
    # the total-silence shape the review found unnamed in the residual.
    # The flag already rode the watcher's heartbeat and `_last_status`; it is
    # published in /status's `watcher` block precisely so this gate can require
    # it (hosted_api.py). Fail open, as everywhere else here: an ABSENT field is
    # a producer that predates the publish (trusted, exactly as before this
    # clause), `true` is a classification this run cannot trust.
    # #14981 review P3 (round 10): the sentence used to say the read "was
    # DEGRADED (a cached set, not this poll's census)", but this arm is ALSO the
    # one a merely MALFORMED flag reaches (`1`, `"true"`, `"yes"`), where no
    # degraded read happened at all — the flag itself is unreadable, so the
    # operator was told the wrong cause and sent to the wrong system. Name both
    # possibilities, in the same vocabulary as the runbook ("not exactly false").
    SCOPE_REASON="watcher.eligible_degraded is true or not exactly false (a degraded/cached set, or a malformed flag — not this poll's census)"
  else
    # Review P2: these KEYS are app-supplied, and the set is newline-delimited.
    # A key carrying a newline would fabricate TWO ids — one of which can be a
    # real team — and silently un-assert it. The shape filter therefore has to
    # run in jq, on the WHOLE key, BEFORE anything is joined into lines: a shell
    # filter downstream is too late, because the split has already happened
    # (`evil\nteamA` yields the perfectly-shaped id `teamA`). Same rule the
    # top-level listing applies to its own prefixes ("skipping unexpected team
    # prefix"), applied to the one data path that trusts app-supplied strings.
    # The end anchor is `\z`, NOT `$`: in jq `$` also matches immediately before
    # a FINAL newline, so a `teamA\n` key passed the `$` form and — once jq -r
    # emitted it and command substitution stripped the newline — became the real,
    # eligible, stale id `teamA`, which the leg then measured and did NOT assert:
    # byte-for-byte the outcome this filter exists to prevent (#14981 review F2,
    # measured on jq-1.7).
    #
    # #14981 review P3: DERIVE FIRST, THEN TRUST. Assigning SCOPE_TRUSTED=1 before
    # the extraction let a failed third `jq` (killed, OOM) publish
    # "CONFIRMED — 0 org(s) outside the sweep's eligible set" — a VERIFIED claim
    # about a classification the run never read, i.e. the same "unknown reads as
    # zero" shape case 125b closes one step earlier. The pool is still asserted in
    # full either way (fail-open), so this arm is disclosure only.
    #
    # #14981 review P3 (round 10): a REFUSAL was invisible, and that is a
    # verified claim about an unread classification. `select(test(…))` drops a
    # refused key while jq still exits 0, so with EVERY key refused the leg fell
    # through to `CONFIRMED — 0 org(s) outside the sweep's eligible set` —
    # measured on jq-1.7 with `{"team A":"not_eligible","team B":"not_eligible"}`,
    # i.e. the very "the whole pool is a DR target" claim this block's own
    # `unknown`/derive-first arms exist to prevent, reached through the shape
    # filter instead. With SOME keys refused, the printed count was silently
    # short of the payload and nothing said so. So ONE jq call returns the
    # survivors AND the refusal count; a refusal is never dropped, and an
    # all-refused payload is UNKNOWN rather than a confirmed zero. The direction
    # is unchanged — a refused key is not in the exclusion set, so its prefix
    # stays asserted (fail open).
    if ! SCOPE_KEYS="$(printf '%s' "$SCOPE_STATUS" | jq -c \
        'if (.per_team|type)=="object" then
           [ (.per_team|to_entries[]|select(.value=="not_eligible")|.key) ] as $all
           | [ (.per_team|to_entries[]|select(.value=="departed")|.key) ] as $dep
           | { ids: [ $all[] | select(test("\\A[A-Za-z0-9_-]+\\z")) ],
               refused: ([ $all[] | select(test("\\A[A-Za-z0-9_-]+\\z")|not) ] | length),
               departed_ids: [ $dep[] | select(test("\\A[A-Za-z0-9_-]+\\z")) ],
               departed_refused: ([ $dep[] | select(test("\\A[A-Za-z0-9_-]+\\z")|not) ] | length) }
         else { ids: [], refused: 0, departed_ids: [], departed_refused: 0 } end' \
        2>/dev/null)"; then
      NOT_ELIGIBLE_IDS=""
      DEPARTED_IDS=""
      SCOPE_REASON="eligibility keys unreadable this run"
    else
      NOT_ELIGIBLE_IDS="$(printf '%s' "$SCOPE_KEYS" | jq -r '.ids[]' 2>/dev/null || true)"
      # #15104: the departed population is read from the SAME one-shot result, so
      # the two populations can never disagree about which payload they describe.
      DEPARTED_IDS="$(printf '%s' "$SCOPE_KEYS" | jq -r '.departed_ids[]' 2>/dev/null || true)"
      SCOPE_REFUSED_COUNT="$(printf '%s' "$SCOPE_KEYS" | jq -r '.refused // empty' 2>/dev/null || true)"
      DEPARTED_REFUSED_COUNT="$(printf '%s' "$SCOPE_KEYS" | jq -r '.departed_refused // 0' 2>/dev/null || true)"
      # #15104: the provenance of the departed population, read from the SAME
      # response this probe already holds. Only exactly `false`/absent reads as a
      # certified population (the `eligible_degraded` form): `true`, `1`, `"true"`
      # or anything else that is not exactly false is treated as CARRIED, so a
      # malformed flag can only make the disclosure MORE cautious.
      if printf '%s' "$SCOPE_STATUS" | jq -e '(.watcher.departed_carried as $c | $c == null or $c == false)' >/dev/null 2>&1; then
        DEPARTED_CARRIED=0
      else
        DEPARTED_CARRIED=1
      fi
      case "$SCOPE_REFUSED_COUNT" in
        ''|*[!0-9]*)
          NOT_ELIGIBLE_IDS=""
          DEPARTED_IDS=""
          SCOPE_REFUSED_COUNT=0
          SCOPE_REASON="eligibility key counts unreadable this run"
          ;;
        *)
          if [ "$SCOPE_REFUSED_COUNT" -gt 0 ] && [ -z "$NOT_ELIGIBLE_IDS" ]; then
            # #15104: this arm makes the scope UNKNOWN. The EXCLUSION is blocked
            # by the loop gate — `org_departed` is consulted only under
            # `[ "$SCOPE_TRUSTED" = "1" ]`, and no arm can reach the loop with a
            # trusted verdict and no readable population — so nothing is
            # un-asserted here. `DEPARTED_IDS` is deliberately NOT cleared: one
            # live mechanism, not two, because two inert-in-isolation guards make
            # a case that reddens only for their conjunction (measured in review
            # cycle 4: the clearing alone made the gate removal unobservable).
            # The verdict line and the disclosure line are inside
            # `SCOPE_TRUSTED=1` blocks, so the stale counter cannot be published
            # either.
            SCOPE_REASON="every not_eligible key failed the id-shape filter (${SCOPE_REFUSED_COUNT} refused, 0 measured) — the labels were not readable as ids"
          else
            case "$DEPARTED_REFUSED_COUNT" in
              ''|*[!0-9]*)
                # #15104: an unreadable departed count means the classification
                # was not readable this run. Drop the WHOLE verdict (fail open →
                # assert every prefix) rather than publish a departed population
                # of zero that was never measured — the "unknown reads as zero"
                # shape this probe refuses everywhere else.
                NOT_ELIGIBLE_IDS=""
                DEPARTED_IDS=""
                SCOPE_REFUSED_COUNT=0
                SCOPE_REASON="departed key counts unreadable this run"
                ;;
              *)
                # #15104 review P2: SYMMETRIC with the not_eligible arm above —
                # "every departed key was refused" is not a measured zero either,
                # and reporting it as one publishes a verified claim about a
                # classification this run did not read (the #14981 round-10
                # defect, one population over). A PARTIAL refusal still passes
                # and is disclosed in SCOPE_REFUSED_NOTE.
                if [ "$DEPARTED_REFUSED_COUNT" -gt 0 ] && [ -z "$DEPARTED_IDS" ]; then
                  NOT_ELIGIBLE_IDS=""
                  DEPARTED_IDS=""
                  SCOPE_REFUSED_COUNT=0
                  SCOPE_REASON="every departed key failed the id-shape filter (${DEPARTED_REFUSED_COUNT} refused, 0 measured) — the labels were not readable as ids"
                else
                  SCOPE_TRUSTED=1
                fi
                ;;
            esac
          fi
          ;;
      esac
    fi
  fi
fi
if [ "$SCOPE_TRUSTED" = "1" ]; then
  # #14981 review P3 (round 10): a PARTIAL refusal is disclosed on the verdict
  # line. "N org(s) outside" beside a key the filter dropped reads as the whole
  # population when it is not; the refused prefix is still asserted, so the
  # sentence has to say that too. The all-refused shape never reaches this arm
  # (it is UNKNOWN above), so the zero branch needs no note.
  SCOPE_REFUSED_NOTE=""
  if [ "${SCOPE_REFUSED_COUNT:-0}" -gt 0 ]; then
    SCOPE_REFUSED_NOTE="; ${SCOPE_REFUSED_COUNT} not_eligible key(s) failed the id-shape filter (asserted as in-scope, not counted)"
  fi
  # #15104 review P2: a refused `departed` key is the SAME #14981 round-10 defect
  # one population over — the disclosure count would be silently short of the
  # payload and the refused prefix is still asserted. Say both.
  if [ "${DEPARTED_REFUSED_COUNT:-0}" -gt 0 ]; then
    SCOPE_REFUSED_NOTE="${SCOPE_REFUSED_NOTE}; ${DEPARTED_REFUSED_COUNT} departed key(s) failed the id-shape filter (asserted as in-scope, not counted)"
  fi
  if [ -n "$NOT_ELIGIBLE_IDS" ]; then
    log "eligibility scope: CONFIRMED — $(printf '%s\n' "$NOT_ELIGIBLE_IDS" | wc -l | tr -d ' ') org(s) outside the sweep's eligible set; measured, not asserted (not DR-covered)${SCOPE_REFUSED_NOTE}"
  elif [ -n "$DEPARTED_IDS" ]; then
    # #15104: "the whole pool is a DR target" would be a FALSE claim on a pool
    # that still holds departed orgs' prefixes, so the zero-out-of-scope sentence
    # is only printed when there is no departed population either.
    log "eligibility scope: CONFIRMED — 0 org(s) outside the sweep's eligible set; $(printf '%s\n' "$DEPARTED_IDS" | awk 'NF { n++ } END { print n+0 }') org(s) have NO control-plane row (departed — named on the next line)${SCOPE_REFUSED_NOTE}"
  else
    log "eligibility scope: CONFIRMED — 0 org(s) outside the sweep's eligible set (the whole pool is a DR target)${SCOPE_REFUSED_NOTE}"
  fi
  if [ -n "$DEPARTED_IDS" ]; then
    # #15104 (Decision 1B): counted and DISCLOSED, never asserted. This line is
    # the disclosure — the class is worthless if the only place it appears is a
    # label an operator has to go looking for.
    DEPARTED_COUNT="$(printf '%s\n' "$DEPARTED_IDS" | awk 'NF { n++ } END { print n+0 }')"
    if [ "$DEPARTED_CARRIED" = "1" ]; then
      # #15104: the population was established on an earlier poll; THIS poll's
      # census could not support a claim, so the class is carried, not verified.
      # Say which. Calling it CONFIRMED would be the same "publish a verified
      # claim about a classification this run did not read" defect the scope
      # gate refuses everywhere else.
      log "departed orgs: CARRIED — ${DEPARTED_COUNT} org(s) with NO row in the control-plane census own a surviving R2 prefix; this run's census read could not certify the population, so the count is carried from the last poll that could (it may be stale — re-measure before acting). Those prefixes are measured, disclosed and NOT asserted (#15104); their archive age is not a DR failure, and the archives are NOT erased (#15104 Decision 1(A), still owed)."
    else
      log "departed orgs: CONFIRMED — ${DEPARTED_COUNT} org(s) with NO row in the control-plane census own a surviving R2 prefix; those prefixes are measured, disclosed and NOT asserted (#15104). Nothing will ever write them again, so their archive age is not a DR failure — and the archives are NOT erased, which is #15104 Decision 1(A) and is still owed."
    fi
  fi
else
  log "eligibility scope: UNKNOWN (${SCOPE_REASON}) — asserting freshness over the WHOLE pool (fail-open toward alerting)"
fi

# Bucket-scoped probe (head-bucket) — R2's S3 API does not reliably support
# the account-level ListBuckets call from an object-scoped access key.
if [ "$AWS_CLI_MISSING" = "1" ]; then
  # #12135: R2 reachability was NEVER PROBED. A missing client is not a down
  # bucket, and filing R2_DOWN from it would publish a reachability verdict this
  # run did not measure (and could not dedup anyway). R2_OK stays 0 so every
  # listing leg below is skipped, and R2_LIST_OK stays 0 so nothing reads as a
  # measured-empty pool. The missing CLI is already RED + named at the top.
  R2_OK=0
  log "R2 preflight SKIPPED — the aws CLI is missing, so R2 was never probed (state UNKNOWN; no R2_DOWN filed, because a missing client is not a missing bucket)"
elif ! aws s3api head-bucket --endpoint-url "$R2_ENDPOINT" --bucket "$R2_BUCKET" >/dev/null 2>&1; then
  R2_OK=0
  log "R2 preflight failed — filing R2_DOWN"
  file_alert R2_DOWN "[DR] R2_DOWN — backup storage unreachable" \
    "R2 preflight (head-bucket) failed from the driver. Runbook: docs/ops/registry-backup-dr.md" ""
fi

if [ "$R2_OK" = "1" ]; then
  # #3659: decode the top-level listing as JSON, not `--output text`. botocore
  # renders a null JMESPath result as the literal "None" under text — which is
  # indistinguishable from a genuine team id, so an object-EMPTY pool read as a
  # team named "None" (and a real "None" team would be dropped). jq maps an
  # absent CommonPrefixes (`null`) to the measured-EMPTY pool it truly is.
  # The decode is GATED: an unparseable body is UNKNOWN, never an empty pool.
  TOP_ERR="$(mktemp)"
  if TEAMS_JSON="$(aws s3api list-objects-v2 --endpoint-url "$R2_ENDPOINT" \
    --bucket "$R2_BUCKET" --prefix "backups/" --delimiter "/" --query "CommonPrefixes[].Prefix" \
    --output json 2>"$TOP_ERR")"; then
    if TEAMS="$(printf '%s' "$TEAMS_JSON" | jq -r 'if . == null then empty else .[] end' 2>/dev/null)"; then
      R2_LIST_OK=1
    else
      # A body the decoder could not read is not a measured-empty pool.
      R2_LIST_OK=0
      TEAMS=""
      log "R2 top-level listing UNPARSEABLE — pool state is UNKNOWN (not empty)"
    fi
  else
    TEAMS=""
    top_err_txt="$(redact_truncate "$(cat "$TOP_ERR")" 300)"
    log "R2 top-level listing failed — pool state is UNKNOWN (not empty) (${top_err_txt:-no stderr})"
  fi
  rm -f "$TOP_ERR"
  if [ -n "$TEAMS" ]; then
    # Review F5 (security): a predictable /tmp path is a symlink/overwrite
    # hazard on a shared runner and can be read back stale. Use mktemp.
    # #3659: the per-team listing stderr is captured (not /dev/null'd) so a
    # genuine failure is DIAGNOSABLE — mirroring the top-level listing's stderr
    # capture. Without it the run log carried only the driver's own sentence and
    # could not be told apart from the empty-prefix edge case it was hitting.
    DEFAULT_ERR="$(mktemp)"
    FLAT_ERR="$(mktemp)"
    # `while read` rather than `for $TEAMS`: an unquoted expansion word-splits
    # AND glob-expands, so a bucket key containing `*` or whitespace would
    # fabricate team names carried into R2 keys and incident titles (security
    # review). Skip keys that are not our validated team-id shape.
    while IFS= read -r prefix; do
      [ -n "$prefix" ] || continue
      org_id="$(basename "$prefix")"
      case "$org_id" in
        ''|*[!A-Za-z0-9_-]*)
          log "skipping unexpected team prefix '${prefix}' (not a valid team id)"
          continue
          ;;
      esac
      R2_TEAM_COUNT=$((R2_TEAM_COUNT + 1))
      # #14981: is this prefix a DR target? Still MEASURED either way (the age
      # is real evidence and an operator may need it), just not ASSERTED when
      # the sweep does not serve the org. Skipping the measurement instead
      # would also skip the listing calls, which is what keeps R2_LIST_OK
      # honest on a genuine storage fault.
      org_scoped=1
      # #15104: the parenthetical a reader sees for an EXCLUDED prefix depends on
      # WHY it was excluded — a deleted org and an eligibility gate are different
      # investigations. The default sentence is #14981's, unchanged.
      org_scope_note="outside the sweep's eligible set (not DR-covered)"
      if ! org_in_scope "$org_id"; then
        org_scoped=0
        SCOPED_OUT_COUNT=$((SCOPED_OUT_COUNT + 1))
      elif [ "$SCOPE_TRUSTED" = "1" ] && org_departed "$org_id"; then
        # #15104: the org's control-plane row is GONE (the watcher says so from a
        # CERTIFIED census) while the prefix survives. Nothing will ever write it
        # again, so its age is not a DR failure — and it is NOT `not_eligible`
        # either: the cause is a deleted org, not the tier/backup_enabled gate,
        # and "not_eligible" would send a triager to the wrong system.
        org_scoped=0
        DEPARTED_OUT_COUNT=$((DEPARTED_OUT_COUNT + 1))
        org_scope_note="its organization no longer exists (departed org — no control-plane row)"
      fi
      # #2375: DEFAULT-graph freshness ONLY — nested default segment
      # (backups/{org_id}/default/) + legacy flat (pre-#2313 default dumps;
      # flat keys start with the dump year "2xxx" so the 2-prefix never
      # matches custom nested gids g_*). The pre-#2375 leg took the newest
      # dump.enc under the WHOLE team prefix, so a team whose DEFAULT failed
      # for > STALE_MIN while a custom graph backed up fresh read "not
      # stale" — exactly the app-down case this leg exists to cover. A
      # legacy-flat classification index (#2370) additionally excludes
      # C5-era custom flat dumps when present (flat-only fallback is parity
      # pre-index).
      # #3659: the DEFAULT-archive listing must be TOTAL on an empty prefix.
      # S3 omits `Contents` entirely when nothing matches, and a `sort_by()`
      # aggregator over that absent element raises JMESPathTypeError, so the
      # aws CLI exits non-zero — an EMPTY prefix was read as a LISTING
      # FAILURE, set the GLOBAL R2_LIST_OK=0, and escalated to a platform-wide
      # R2_UNLISTABLE while the top-level listing had succeeded in the same run.
      # The plain projection is total (absent/empty -> `null`/`[]`) and jq
      # takes the max — the same `max(LastModified)` shape the legacy-flat leg
      # already uses. An empty prefix is a MEASURED result, not an outage.
      default_ok=1
      newest=""
      if ! default_raw="$(aws s3api list-objects-v2 --endpoint-url "$R2_ENDPOINT" \
        --bucket "$R2_BUCKET" --prefix "backups/${org_id}/default/" \
        --query "Contents[?ends_with(Key, 'dump.enc')].LastModified" \
        --output json 2>"$DEFAULT_ERR")"; then
        default_ok=0
        default_err_txt="$(redact_truncate "$(cat "$DEFAULT_ERR")" 300)"
        log "team ${org_id}: default-archive listing FAILED — freshness UNKNOWN (${default_err_txt:-no stderr})"
      else
        newest="$(printf '%s' "$default_raw" | jq -r 'if type == "array" and length > 0 then max else empty end' 2>/dev/null || true)"
      fi
      flat_ok=1
      if ! flat_list="$(aws s3api list-objects-v2 --endpoint-url "$R2_ENDPOINT" \
        --bucket "$R2_BUCKET" --prefix "backups/${org_id}/2" \
        --query "Contents[?ends_with(Key, 'dump.enc')].[Key,LastModified]" \
        --output json 2>"$FLAT_ERR")"; then
        flat_list="[]"
        flat_ok=0
        flat_err_txt="$(redact_truncate "$(cat "$FLAT_ERR")" 300)"
        log "team ${org_id}: legacy-flat listing FAILED — freshness UNKNOWN (${flat_err_txt:-no stderr})"
      elif [ -z "$flat_list" ] || [ "$flat_list" = "null" ]; then
        # #3659: an EMPTY flat prefix is MEASURED too. botocore renders an
        # absent `Contents` as the JSON literal `null` (not `[]`), which the
        # `[ "$flat_list" != "[]" ]` guard would treat as a non-empty pool and
        # route into flat classification — where an index-read error would
        # blank a MEASURED default archive and file a false R2_UNLISTABLE. Normalize
        # null/empty to the empty list.
        flat_list="[]"
      fi
      if [ "$default_ok" = "0" ] || [ "$flat_ok" = "0" ]; then
        # A failed per-team listing CALL is unmeasurable, never "no archive"
        # (review R2a) — but it must NOT swallow the leg that DID answer
        # (#3659 defect 2: the old code `continue`d here before consuming
        # flat_list, so a legacy-flat default archive was never measured).
        R2_LIST_OK=0
      fi
      if [ "$default_ok" = "0" ] && [ "$flat_ok" = "0" ]; then
        # BOTH legs unmeasured — nothing to evaluate for this org. The pool is
        # already flagged unmeasurable (R2_LIST_OK=0) above.
        continue
      fi
      if [ "$flat_ok" = "1" ] && [ -n "$flat_list" ] && [ "$flat_list" != "[]" ]; then
        # Review P2 (bug-deep): a FAILED read of the classification index is
        # NOT "no index" — a custom flat could then be misread as a default
        # dump and mask a stale default. Only a definitive absence
        # (NoSuchKey/404) means the pre-#2370 parity.
        idx=""; idx_rc=0
        idx="$(r2_get_state "ops/legacy-flat-index/${org_id}.json")" || idx_rc=$?
        if [ "$idx_rc" != "0" ] && [ "$idx_rc" != "1" ]; then
          log "team ${org_id}: legacy-flat index read FAILED — freshness UNKNOWN"
          R2_LIST_OK=0
          continue
        fi
        if [ -n "$idx" ] && [ "$(printf '%s' "$idx" | jq -r 'type' 2>/dev/null)" = "object" ]; then
          flat_newest="$(printf '%s' "$flat_list" | jq -r --argjson idx "$idx" \
            '[.[] | select((($idx[(.[0] | split("/")[1] + "/" + split("/")[2])].graph_id) // "") == "" or ($idx[(.[0] | split("/")[1] + "/" + split("/")[2])].graph_id) == "default") | .[1]] | max // empty' 2>/dev/null || true)"
        else
          # no index (pre-#2370) — flat pool is default parity
          flat_newest="$(printf '%s' "$flat_list" | jq -r '[.[] | .[1]] | max // empty' 2>/dev/null || true)"
        fi
        if [ -n "$flat_newest" ]; then
          if [ -n "$newest" ]; then
            newest="$(printf '%s\n%s' "$newest" "$flat_newest" | sort | tail -1)"
          else
            newest="$flat_newest"
          fi
        fi
      fi
      if [ -n "$newest" ]; then
        newest_ts="$(date -d "$newest" +%s 2>/dev/null || echo 0)"
        if [ "$newest_ts" = "0" ]; then
          # An unparseable timestamp is an unmeasurable pool — fail loud, never
          # report it fresh.
          # #10234 review P3 (round 19): this value is app-controlled and THIS
          # line reaches the Actions log, while the round-18 fix redacted only
          # the filed body (`UNPARSEABLE_TEAMS`, below). Same value, other
          # channel — an unredacted secret shape here is the leak 78q exists to
          # prevent, so scrub and bound BOTH channels or the fix is half a fix.
          # #14981: still LOGGED for an out-of-scope prefix (a corrupt stamp is a
          # real defect an operator may want) but it does not red a pool the
          # sweep never serves.
          if [ "$org_scoped" = "1" ]; then
            log "team ${org_id}: unparseable archive timestamp '$(redact_truncate "$newest" 80)' — treating pool as stale"
            POOL_STALE=1
            # #10234 review P2 (round 4): this is the ONLY pool-stale cause with no
            # healthy reading. The other two are ambiguous — "team prefix present
            # but no default archive" is exactly what a team whose DEFAULT graph is
            # legitimately empty looks like while a CUSTOM graph archives (the
            # driver's own `no_teams|no_work` arm resolves SWEEP_NO_COVERAGE on that
            # reading, and #2375 keeps this leg DEFAULT-only). Gate on THIS flag,
            # not on the pooled POOL_STALE, or a healthy custom-only team would red
            # every timeout run forever.
            POOL_UNPARSEABLE=1
            # #4994: the pooled incident names its tenants. Record this one too,
            # or an operator holding the incident cannot tell which LastModified
            # to fix without the 90-day run log.
            UNPARSEABLE_COUNT=$(( ${UNPARSEABLE_COUNT:-0} + 1 ))
            UNPARSEABLE_TEAMS="${UNPARSEABLE_TEAMS}- ${org_id} — newest archive timestamp '$(redact_truncate "$newest" 80)' could not be parsed
"
          else
            log "team ${org_id}: unparseable archive timestamp '$(redact_truncate "$newest" 80)' — ${org_scope_note}, not asserted"
          fi
        else
          age_min=$(( ($(date +%s) - newest_ts) / 60 ))
          if [ "$age_min" -gt "$STALE_MIN" ]; then
            if [ "$org_scoped" = "1" ]; then
              # #4994: ACCUMULATE, never file per tenant — the pooled incident is
              # written once after the loop, naming every stale team. The tenants
              # are also recorded in the log so a run's evidence survives even
              # when the pooled create fails.
              log "team ${org_id}: newest archive ${age_min}m old — pool stale (direct leg)"
              STALE_TEAM_COUNT=$((STALE_TEAM_COUNT + 1))
              STALE_TEAMS="${STALE_TEAMS}- ${org_id} — newest archive ${age_min}m old
"
            else
              # #14981: the age is REAL and stays in the log (an operator may
              # need it), but the sweep will never write this org again, so it is
              # not a DR failure. Counting it made the pool permanently unfresh
              # and the recovery window unreachable.
              log "team ${org_id}: newest archive ${age_min}m old — ${org_scope_note}, not counted"
            fi
          fi
          if [ "$age_min" -gt "$DRIVER_DOWN_MIN" ] && [ "$org_scoped" = "1" ]; then
            POOL_STALE=1
          fi
        fi
      else
        if [ "$default_ok" = "1" ] && [ "$flat_ok" = "1" ]; then
          # Team prefix present but BOTH legs measured EMPTY: this graph has
          # NO restorable dump. Never-backed-up is worse than old, so a
          # disabled sweep must not read this as a fresh pool (#2796 review
          # R5). Only reachable when the listings ANSWERED (an empty prefix is
          # a measurement, not a failure — #3659).
          # #14981: an out-of-scope prefix with no dump is the residue of an org
          # that left the eligible set — it is measured and logged, not asserted.
          if [ "$org_scoped" = "1" ]; then
            log "team ${org_id}: team prefix present but no default archive — treating pool as stale"
            POOL_STALE=1
          else
            log "team ${org_id}: prefix present but no default archive — ${org_scope_note}, not counted"
          fi
        else
          # An absence we could not confirm is NOT an absence (unknown != no
          # archive): a failed listing call leaves this org unmeasured, and
          # the pool is already flagged unmeasurable above. Never fabricate a
          # "no default archive" from a read that did not answer (#3659
          # defect 3).
          log "team ${org_id}: no archive measured (a listing call failed) — pool UNKNOWN"
        fi
      fi
    done < <(printf '%s\n' "$TEAMS" | tr '\t' '\n')
    rm -f "$DEFAULT_ERR" "$FLAT_ERR"
  fi
fi

# A preflight that passes but a listing that fails is a PARTIAL storage outage:
# the pool cannot be measured, so freshness/coverage cannot be verified (review
# P3, coherence). This is the same "unknown ≠ empty" rule as everywhere else
# and it must not be green just because the sweep claims a backup. #3147: this
# is the LISTING tier, `R2_UNLISTABLE` — R2 ANSWERED (the preflight passed), so
# the reachability kind would be a false label; its self-heal already requires
# a measured pool, so it will not be closed by the same blind run.
if [ "$R2_OK" = "1" ] && [ "$R2_LIST_OK" != "1" ]; then
  log "R2 preflight passed but the pool listing failed — storage is reachable but unlistable; filing R2_UNLISTABLE"
  file_alert R2_UNLISTABLE "[DR] R2_UNLISTABLE — backup storage not listable" \
    "head-bucket succeeded but one or more list-objects-v2 calls failed (R2_LIST_OK=0). The pool cannot be measured, so archive freshness and coverage cannot be verified. Check the R2 access key's ListObjects permission." ""
fi

# ── 0b. the POOLED pool-stale incident (#4994) ──────────────────────────────
# ONE systemic pool fault = ONE incident naming the N tenants.
#
# Why pooled and why driver-owned (recorded decision, #5047 comment
# 2026-09-24; option A1 of this issue): the direct-R2 leg is the only freshness
# signal that survives an app-down crash-loop, so it must file — but it cannot
# resolve PER TENANT. `STALE` is watcher-owned (tortoise/alert_store.py
# KIND_OWNERS) because the watcher reads each org's archive in-process; a
# per-tenant incident filed here would never be cleared by the driver
# (`resolve_global` refuses a non-driver kind) and its sentinel would then
# swallow the next genuine recurrence — the exact stranding this pooling
# avoids. Per-tenant residual visibility therefore stays with the watcher's own
# per-org `STALE`, and the tenants this leg measured are named in THIS body.
#
# Recovery uses a resolve-side threshold (N consecutive measured-fresh runs),
# not a single reading: the pool measurement can flap at the freshness
# boundary, and an immediate clear would close an incident on the reading that
# proves least (anti-flap — the convergent practice: Datadog recovery
# thresholds, Grafana `keep_firing_for`).
#
# #3146: the threshold and its counting are now the GENERIC per-kind mechanism
# (`recovery_streak_for POOL_STALE` + `alert_streak_*`), not a bespoke block —
# one hysteresis implementation in the driver, with `BACKUP_POOL_RESOLVE_STREAK`
# kept working as this kind's override.
# "Measured fresh" is a POSITIVE measurement of the WHOLE DR-COVERED pool
# (#14981): every listing answered (R2_LIST_OK=1), the preflight passed
# (R2_OK=1), and no team IN SCOPE is stale or archive-less (STALE_TEAM_COUNT=0,
# POOL_STALE=0) — a prefix the scope probe put outside the sweep's eligible set
# is measured — and logged when stale, unparseable or archive-less — but
# contributes to neither counter, which is exactly
# what makes the recovery window reachable. An unmeasurable pool is never read
# as fresh — the same rule as everywhere else in this driver.
POOL_MEASURED_FRESH=0
if [ "$R2_OK" = "1" ] && [ "$R2_LIST_OK" = "1" ] && [ "$STALE_TEAM_COUNT" = "0" ] && [ "$POOL_STALE" = "0" ]; then
  POOL_MEASURED_FRESH=1
fi
# #14981: name the population, not just the verdict. "the pool is fresh" over a
# pool that is two thirds out of scope reads as a contradiction in the log
# unless the scope is stated on the same line as the counts.
# Review P3: and NEVER print the counts as a measurement when the pool was not
# measured — an all-zero line from a skipped leg is the "unknown reads as empty"
# shape R2_LIST_OK exists to prevent.
# #14981 review F4: `SCOPED_OUT_COUNT` stays 0 on every run whose scope probe did
# NOT confirm a population, so printing it unconditionally reports a
# classification the run never read — the same "unknown reads as zero" shape this
# block already refuses for the pool counts, and the reason the note is computed
# from the scope verdict instead of from the counter.
if [ "$SCOPE_TRUSTED" = "1" ]; then
  POOL_SCOPE_NOTE="${SCOPED_OUT_COUNT} outside the sweep's eligible set (not DR-covered, not asserted)"
  # #15104: the departed population is counted SEPARATELY, because it is a
  # different exclusion for a different reason. Printing it under the #14981
  # sentence sent an operator to the eligibility gate for an org that was
  # DELETED.
  if [ "${DEPARTED_OUT_COUNT:-0}" -gt 0 ]; then
    POOL_SCOPE_NOTE="${POOL_SCOPE_NOTE}, ${DEPARTED_OUT_COUNT} with no control-plane row (departed org, not asserted)"
  fi
else
  # #14981 review P3 (round 10): this read "(nothing out of scope)", which is a
  # claim about the POPULATION — and the scope is UNKNOWN, so no run measured
  # it. What IS true is what the gate does: nothing is excluded from the
  # assertion. Say the behaviour, not the unmeasured population.
  POOL_SCOPE_NOTE="scope UNKNOWN, so every org in the pool is asserted (none excluded)"
fi
if [ "$R2_OK" = "1" ] && [ "$R2_LIST_OK" = "1" ]; then
  log "pool: ${R2_TEAM_COUNT} prefix(es) measured, ${POOL_SCOPE_NOTE}, ${STALE_TEAM_COUNT} asserted stale (> ${STALE_MIN}m)"
elif [ "$R2_OK" = "1" ]; then
  # #14981 review P3 (round 11): `SCOPED_OUT_COUNT` is incremented INSIDE the
  # per-prefix loop, so a run that reached ZERO prefixes publishes 0 by
  # CONSTRUCTION — and the note would print '<0> outside the sweep's eligible
  # set' as if the split had been measured, on the one run whose prefix census
  # never ran. That is the same "unknown reads as zero" shape this block refuses
  # for the pool counts, one counter over. When the census did not run, name the
  # population as unmeasured and state only the BEHAVIOUR (nothing was
  # excluded), which is all this run can know.
  PARTIAL_SCOPE_NOTE="$POOL_SCOPE_NOTE"
  if [ "${R2_TEAM_COUNT}" = "0" ]; then
    # #14981 review F9 (round 13b): the previous sentence said "every org the pool
    # would have named is asserted" — but `SCOPE_TRUSTED=1` and `R2_TEAM_COUNT=0`
    # hold TOGETHER (the scope probe reads /status; the census reads R2), so a run
    # with a CONFIRMED scope printed that sentence one line under
    # "N org(s) outside … not asserted": two claims, one line apart, that refute
    # each other.
    #
    # ⛔ It must NOT simply reuse `$POOL_SCOPE_NOTE` either: that note is built
    # from `SCOPED_OUT_COUNT`, which is incremented INSIDE the per-prefix loop, so
    # a 0-prefix run makes it "0 outside …" BY CONSTRUCTION — the "unknown reads
    # as zero" shape this block exists to refuse. The confirmed count comes from
    # the scope VERDICT instead (`NOT_ELIGIBLE_IDS`, measured independently of the
    # census), so the disclosure survives WITHOUT turning an unmeasured counter
    # into a measurement.
    if [ "$SCOPE_TRUSTED" = "1" ]; then
      CONFIRMED_OUT_COUNT="$(printf '%s\n' "$NOT_ELIGIBLE_IDS" | awk 'NF { n++ } END { print n+0 }')"
      PARTIAL_SCOPE_NOTE="prefix population UNKNOWN (0 reached): the out-of-scope count is UNMEASURED and no prefix was excluded by this leg; ${CONFIRMED_OUT_COUNT} org(s) are outside the sweep's eligible set and are NOT asserted by this run (see the eligibility scope line)"
    else
      PARTIAL_SCOPE_NOTE="prefix population UNKNOWN (0 reached): the out-of-scope count is UNMEASURED and no prefix was excluded by this leg; the scope is UNKNOWN, so nothing is excluded from the assertion"
    fi
  fi
  log "pool: PARTIAL (R2_LIST_OK=0) — ${R2_TEAM_COUNT} prefix(es) reached, ${PARTIAL_SCOPE_NOTE}, ${STALE_TEAM_COUNT} asserted stale; pool freshness UNKNOWN"
else
  log "pool: NOT MEASURED (R2_OK=0) — freshness UNKNOWN, which is not an empty pool"
fi

# #10234 review P2 (round 4): the pooled incident must also cover an UNPARSEABLE
# archive timestamp. That cause carries no stale-archive COUNT (STALE_TEAM_COUNT
# stays 0), so before this it filed nothing at all while marking the pool stale —
# and the sweep-timeout arm could then only turn LOUD, i.e. a red with no
# incident, no body and nothing to close. Filing here keeps ONE file site for
# this kind and reuses the dedup/streak machinery below.
if [ "$STALE_TEAM_COUNT" != "0" ] || [ "${POOL_UNPARSEABLE:-0}" = "1" ]; then
  if [ "${POOL_UNPARSEABLE:-0}" = "1" ]; then
    # #10234 review P2 (round 6): emit this for a MIXED pool too. Gating it on
    # STALE_TEAM_COUNT=0 hid the corrupt stamp whenever another team was stale, so
    # an operator fixed the named tenants and the incident stayed open with
    # nothing in its body saying why.
    STALE_TEAMS="${STALE_TEAMS}${UNPARSEABLE_TEAMS}- a team's newest-archive timestamp could not be parsed (AGE UNMEASURABLE, see the log for the specific team); fix the corrupt LastModified
"
  fi
  # #14981 round-9 review P2 — NOT APPLIED HERE, and the reason is recorded so it
  # is not re-proposed: the `SWEEP_NO_COVERAGE` arm below asks the WHOLE-pool count
  # a coverage question after the freshness leg stopped asking it whole-pool, so a
  # residue-only pool with 0 teams backed up reds on a check that cannot resolve.
  # That is a real shape, but it is PRE-EXISTING and DELIBERATE: assertions across
  # cases 5, 8, 23, 27, 31b and 112-117 pin exactly this red, and the incident body
  # glosses the same count ("all-empty_skipped means the enumerated graphs hold no
  # data to write (the pool is residue)"). Reversing it is its own change, filed as
  # **#15001** (a round-11 review measured that the earlier "filed separately" claim
  # had no issue behind it — the filing is now real), and this arm keeps its
  # whole-pool reading until that lands.
  POOL_LIST_NOTE=""
  # #14981: the count above is the DR-COVERED population. Say that in the body,
  # or the next reader compares it with the R2 prefix count and concludes the
  # leg silently stopped measuring.
  if [ "${SCOPED_OUT_COUNT:-0}" -gt 0 ]; then
    POOL_LIST_NOTE="
ℹ️ Scoped to the DR-covered population: ${SCOPED_OUT_COUNT} more team prefix(es) are OUTSIDE the sweep's eligible set (\`per_team: not_eligible\` — the sweep's eligibility gate does not include them), so the sweep will never write them again. The count is taken BEFORE the measurement, so such a prefix may hold an OLD ARCHIVE or NO ARCHIVE AT ALL: it is excluded whether or not its listing answered, and neither its age nor its emptiness is a DR failure (#14981). An excluded prefix is logged when it is stale, unparseable or archive-less — a FRESH one is counted here and appears nowhere else, which is not a gap in the evidence but the reason it is not asserted."
  fi
  # #15104 (Decision 1B): the DEPARTED population is disclosed in its own
  # sentence, with its own cause and its own unresolved obligation. Folding it
  # into the #14981 paragraph would name the wrong remedy (a tier filter) and
  # would quietly drop the fact that the archives still exist.
  if [ "${DEPARTED_OUT_COUNT:-0}" -gt 0 ]; then
    # #15104 review P3: `DEPARTED_OUT_COUNT` is incremented from CARRIED labels
    # too, so an unconditional "NO row in the control-plane census" publishes a
    # CONFIRMED-sounding claim about a population THIS run's census did not
    # certify — the same defect the classification comment above refuses at the
    # log site ("publish a verified claim about a classification this run did not
    # read"). Thread the provenance into the body, not just the log line.
    DEPARTED_PROVENANCE=""
    if [ "${DEPARTED_CARRIED:-}" = "1" ]; then
      DEPARTED_PROVENANCE=" ⚠️ CARRIED population: this run's census read could NOT certify these orgs, so the count and per-team labels are carried from the last poll that could — re-measure before acting on it."
    fi
    POOL_LIST_NOTE="${POOL_LIST_NOTE}
ℹ️ Also scoped out, for a DIFFERENT reason: ${DEPARTED_OUT_COUNT} team prefix(es) belong to org(s) with NO row in the control-plane census (\`per_team: departed\`, #15104).${DEPARTED_PROVENANCE} The sweep only archives orgs it enumerates, so nothing will ever write those prefixes again and their archive age is not a DR failure — asserting it filed an alarm that could never resolve (measured 2026-12-04: 63 of 94 prefixes, 82% of the asserted-stale set, so the pool could never read measured-fresh and this incident's recovery window was INERT). They are MEASURED and counted in the pool total above, never counted as stale. ⚠️ The archives themselves are NOT erased: erasing a departed org's pool is #15104 Decision 1(A), which is destructive, needs owner sign-off, and is still OWED (see \`docs/retention-and-deletion.md\`, the team-account row). This classification is a disclosure layer, not a substitute for it."
  fi
  if [ "$R2_LIST_OK" != "1" ]; then
    # The tenants below WERE measured; the pool as a whole was not. Say so in
    # the body rather than letting a partial measurement read as the full pool.
    # APPEND: assigning here discarded the #14981 scope note on exactly the runs
    # where the asserted count is most likely to be misread (review P3).
    POOL_LIST_NOTE="${POOL_LIST_NOTE}
⚠️ The pool listing did NOT complete this run (R2_LIST_OK=0), so this is what WAS measured, not the whole pool (see the R2_UNLISTABLE incident for the storage fault)."
  fi
  POOL_AGE_CAVEAT=""
  [ "${POOL_UNPARSEABLE:-0}" = "1" ] && [ "${STALE_TEAM_COUNT:-0}" = "0" ] && POOL_AGE_CAVEAT=" (and an archive timestamp could not be read, so the pool's age is UNMEASURABLE — this zero is NOT a healthy reading)"
  POOL_STALE_BODY="The driver's direct R2 freshness leg (app-independent) measured ${STALE_TEAM_COUNT} team default archive(s) older than BACKUP_STALE_THRESHOLD_MIN (${STALE_MIN}m)${POOL_AGE_CAVEAT}:

${STALE_TEAMS}
Per-tenant STALE incidents are watcher-owned (the watcher resolves them per org, in-process); this pooled incident is the driver-side record of the same systemic fault and self-heals once the pool is measured fresh on $(recovery_streak_for POOL_STALE) consecutive runs.${POOL_LIST_NOTE}"
  if [ "${STALE_TEAM_COUNT:-0}" != "0" ]; then
    POOL_STALE_SUMMARY="${STALE_TEAM_COUNT} team default archive(s) older than ${STALE_MIN}m"
    [ "${POOL_UNPARSEABLE:-0}" = "1" ] && POOL_STALE_SUMMARY="${POOL_STALE_SUMMARY}, and an archive timestamp could not be parsed (${UNPARSEABLE_COUNT} team(s) age UNMEASURABLE)"
  else
    POOL_STALE_SUMMARY="an archive timestamp could not be parsed (pool age UNMEASURABLE, ${UNPARSEABLE_COUNT} team(s))"
  fi
  file_alert POOL_STALE \
    "[DR] POOL_STALE — ${POOL_STALE_SUMMARY}" \
    "$POOL_STALE_BODY" ""
  # The pool is NOT fresh this run, so any accumulated recovery count is
  # reset: a stale run between two fresh readings must restart the count, or a
  # flapping pool would clear on two readings that were never consecutive.
  # (`file_alert`'s adoption path resets too; this covers the runs where the
  # incident is not on record yet or its sentinel cannot carry a count.)
  alert_streak_set POOL_STALE "" 0 || true
elif [ "$POOL_MEASURED_FRESH" = "1" ]; then
  # #3146: the generic gate inside `resolve_global` counts this healthy reading
  # and closes only once the declared window of CONSECUTIVE measured-fresh runs
  # is reached.
  resolve_global POOL_STALE "Resolved — the direct-R2 leg measured the WHOLE DR-covered pool fresh (every team prefix inside the sweep's eligible set) on $(recovery_streak_for POOL_STALE) consecutive runs (a team's archive must not recover on one reading)."
else
  # Measured but NOT fresh (a team with no archive at all, or a pool the
  # listings could not measure). There is no recovery evidence here, so the
  # incident stays open and the count resets. Never resolve off a reading that
  # did not measure.
  alert_streak_set POOL_STALE "" 0 || true
  if [ "$R2_OK" = "1" ] && [ "$R2_LIST_OK" = "1" ]; then
    log "self-heal: the R2 pool is measured but NOT fresh (a team has no default archive, or one is older than ${DRIVER_DOWN_MIN}m) — leaving POOL_STALE open"
  fi
fi

# ── 1. pre-flight status ────────────────────────────────────────────────────
STATUS=""
if [ "$SIMULATE_APP_DOWN" = "true" ]; then
  log "simulate_app_down: pointing pre-flight at a dead URL"
  STATUS=""
else
  STATUS="$(curl -sS -m 20 -H "Authorization: Bearer $KEY" \
    "${API}/v1/internal/backups/status" 2>/dev/null || true)"
fi

if [ -z "$STATUS" ]; then
  # connect/DNS/timeout/5xx-without-app-body → APP_DOWN. The direct-R2 pooled
  # POOL_STALE filing above already ran, so the app-down case still surfaces
  # staleness (that leg is deliberately app-independent).
  # #2796 (review P2-3): an app-down run is a BROKEN pipeline — file the
  # incident and go RED (finish reads the LOUD flag). The old exit 0 is what
  # let a 31-day outage hide behind 40 green runs.
  log "app unreachable — filing APP_DOWN"
  file_alert APP_DOWN "[DR] APP_DOWN — app unreachable" \
    "The hosted API did not answer /status. Runbook: docs/ops/registry-backup-dr.md" ""
  finish
fi

# #2796 (review R5): require a real boolean. A missing/mistyped .enabled
# (schema drift) or a non-JSON 200 body must fail CLOSED — the pre-fix
# `// false` default read both as a deliberate pause (silent).
ENABLED="$(printf '%s' "$STATUS" | jq -r 'if (.enabled|type)=="boolean" then (.enabled|tostring) else "unknown" end' 2>/dev/null || echo unknown)"
STORAGE_ERR="$(printf '%s' "$STATUS" | jq -r '.storage_error // empty' 2>/dev/null || true)"
CONFIG_ERR="$(printf '%s' "$STATUS" | jq -r '.config_error // empty' 2>/dev/null || true)"
# #2796 (review R2/R4): these strings get PUBLISHED to a public GitHub issue +
# Telegram, and the app's error text can embed key material (e.g.
# backup_config.py's "must be base64 (got '<key prefix>'...)"). Redact first.
CONFIG_ERR_SAFE="$(redact "$CONFIG_ERR")"
STORAGE_ERR_SAFE="$(redact "$STORAGE_ERR")"
LAST_SWEEP_AT="$(printf '%s' "$STATUS" | jq -r '.last_sweep.last_sweep_at // empty' 2>/dev/null || true)"
# Review R2a/R2b/Security: `last_sweep` carries `graph_failures[].error` (raw
# per-graph exception text) and is published in an incident body — redact it.
LAST_SWEEP_SAFE="$(redact "$(printf '%s' "$STATUS" | jq -c '.last_sweep' 2>/dev/null || echo null)")"
log "status: enabled=$ENABLED storage_error=${STORAGE_ERR_SAFE:-none} config_error=${CONFIG_ERR_SAFE:-none}"
# #5028: `per_team` (the whole org census) is serialized BEFORE `last_sweep`, so
# a 600-char truncation of the raw blob ALWAYS cuts the sweep OUTCOME off the
# end — the one field a diagnosis needs. Log the outcome untruncated on its own
# line so it can never be hidden behind the roster.
ORG_COUNT="$(printf '%s' "$STATUS" | jq -r 'if (.per_team|type)=="object" then (.per_team|length|tostring) else "unknown" end' 2>/dev/null || echo unknown)"
[ -n "$ORG_COUNT" ] || ORG_COUNT=unknown
log "sweep outcome: last_sweep=$LAST_SWEEP_SAFE orgs=$ORG_COUNT"
log "raw status: $(redact_truncate "$STATUS" 600)"

if [ "$ENABLED" = "unknown" ]; then
  # Fail CLOSED, never silent: an unclassifiable /status must not look like a
  # deliberate pause.
  log "unparseable /status (no boolean .enabled) — filing SWEEP_NO_COVERAGE (job red)"
  file_alert SWEEP_NO_COVERAGE "[DR] SWEEP_NO_COVERAGE — /status unclassifiable" \
    "GET /status returned 200 but carried no boolean .enabled field (schema drift, or a non-JSON body). The driver fails CLOSED rather than reading an unknown shape as a deliberate pause. Check the app version and the /status contract." ""
  fail "unparseable /status — no boolean .enabled field"
  exit 1
fi

# ── 1c. analytics sink ABSENCE (#3944) — NOT gated on the sweep switch ──────
# The #3820 transition half alerts on a write that DEGRADES. A sink that
# silently STOPS emitting produces NO write, so it is invisible there: no
# outcome, no streak, nothing counted. #3944 adds the heartbeat — the app's
# canary writes through the REAL sink path on a fixed cadence, and /status
# carries a last-DELIVERED timestamp plus the app's OWN Period+Grace threshold
# (so the two cannot drift).
#
# This check runs on EVERY driver run, BEFORE the enabled gate below: the
# #3820 D5a decision requires the sink alert never be gated on
# BACKUP_SWEEP_ENABLED (a deliberate backups pause must not hide a dead sink).
#
# `unknown` is NOT `stale`: a missing/malformed block (an older app during a
# rolling deploy) leaves the incident UNCHANGED, exactly as the watcher block
# below does. An app with NO sink intended (selfhost/dev) never fires — the
# local JSONL IS its intended sink. A cold start never fires: "no delivery
# YET" is measured against uptime and is only an incident past the threshold.
ANALYTICS_CONFIGURED="$(printf '%s' "$STATUS" | jq -r 'if (.analytics.configured|type)=="boolean" then (.analytics.configured|tostring) else "unknown" end' 2>/dev/null || echo unknown)"
ANALYTICS_INTENDED="$(printf '%s' "$STATUS" | jq -r 'if (.analytics.intended|type)=="boolean" then (.analytics.intended|tostring) else "unknown" end' 2>/dev/null || echo unknown)"
ANALYTICS_AGE_S="$(printf '%s' "$STATUS" | jq -r 'if (.analytics.age_s|type)=="number" then (.analytics.age_s|tostring) else "unknown" end' 2>/dev/null || echo unknown)"
ANALYTICS_UPTIME_S="$(printf '%s' "$STATUS" | jq -r 'if (.analytics.uptime_s|type)=="number" then (.analytics.uptime_s|tostring) else "unknown" end' 2>/dev/null || echo unknown)"
ANALYTICS_THRESHOLD_S="$(printf '%s' "$STATUS" | jq -r 'if (.analytics.silent_threshold_s|type)=="number" then (.analytics.silent_threshold_s|tostring) else "unknown" end' 2>/dev/null || echo unknown)"
ANALYTICS_ATTEMPTS="$(printf '%s' "$STATUS" | jq -r 'if (.analytics.canary_attempts|type)=="number" then (.analytics.canary_attempts|tostring) else "unknown" end' 2>/dev/null || echo unknown)"
ANALYTICS_SILENT=0
ANALYTICS_FRESH=0
# A shape we cannot compare is NOT the same state as an ABSENT age. jq has
# already proven `.analytics.age_s` is a number (or `unknown`); so:
#
#   absent           (`unknown`)  → "no delivery since boot"  → the UPTIME arm
#   present+decimal  (digits[.digits], <=18 int digits)        → compare
#   present+other    (sign, exponent, hex, whitespace, 2nd dot, int64 overflow)
#                                → UNMEASURABLE  → change NOTHING
#
# Two reasons the third state must not fall through to the uptime arm. (1) A
# PRESENT age proves a delivery happened, so the uptime arm's premise ("no
# delivery since boot") is false by construction — and a NEGATIVE age (a stamp
# at or after the snapshot, which the pre-clamp app revision could publish
# during a rolling deploy) would then FILE a false incident on a healthy sink.
# (2) Truncation is not a parse: jq prints 1.2e16 as `1.2E+16`, whose integer
# part is `1` — it would compare under any threshold and RESOLVE an open
# incident on a grossly stale age. Bash also compares signed 64-bit, so an
# all-digit operand longer than that makes `[ -gt ]` ERROR, and a failed
# comparison must never read as "fresh". A non-compliant /status therefore can
# neither fabricate an incident nor resolve one. The app cannot emit such a
# value: with the clamp, `age_s` is a plain decimal in [0, 1e16) — jq
# normalises to exponent form past 1e16 or below ~1e-6 (measured on jq 1.7.1:
# `1e-4` and `1e-5` render plain, `9e-7` renders `9E-7`), and the app's
# timestamps are microsecond-resolution, so its smallest non-zero age is 1e-6,
# which renders plain. Neither end is a stale sink. Leading zeros cannot occur:
# jq never emits them.
ANALYTICS_AGE_PRESENT=0
ANALYTICS_AGE_INT=""
case "$ANALYTICS_AGE_S" in
  ''|unknown) : ;;
  *)
    ANALYTICS_AGE_PRESENT=1
    case "$ANALYTICS_AGE_S" in
      *[!0-9.]*|.|.*|*.|*.*.*) : ;;
      *)
        ANALYTICS_AGE_INT="${ANALYTICS_AGE_S%%.*}"
        [ "${#ANALYTICS_AGE_INT}" -le 18 ] || ANALYTICS_AGE_INT=""
        ;;
    esac
    ;;
esac
ANALYTICS_UPTIME_INT=""
case "$ANALYTICS_UPTIME_S" in
  ''|*[!0-9.]*|.|.*|*.|*.*.*) : ;;
  *)
    ANALYTICS_UPTIME_INT="${ANALYTICS_UPTIME_S%%.*}"
    [ "${#ANALYTICS_UPTIME_INT}" -le 18 ] || ANALYTICS_UPTIME_INT=""
    ;;
esac
ANALYTICS_THRESHOLD_INT=""
case "$ANALYTICS_THRESHOLD_S" in
  ''|*[!0-9.]*|.|.*|*.|*.*.*) : ;;
  *)
    ANALYTICS_THRESHOLD_INT="${ANALYTICS_THRESHOLD_S%%.*}"
    [ "${#ANALYTICS_THRESHOLD_INT}" -le 18 ] || ANALYTICS_THRESHOLD_INT=""
    ;;
esac
if [ "$ANALYTICS_INTENDED" = "true" ] && [ -n "$ANALYTICS_THRESHOLD_INT" ]; then
  if [ -n "$ANALYTICS_AGE_INT" ]; then
    # TWO probes, not one: the comparison must be observed to have SUCCEEDED
    # before it decides anything. A single `if ... else FRESH` would treat a
    # comparison ERROR as freshness (the R3 P1 regression).
    if [ "$ANALYTICS_AGE_INT" -gt "$ANALYTICS_THRESHOLD_INT" ] 2>/dev/null; then
      ANALYTICS_SILENT=1
    elif [ "$ANALYTICS_AGE_INT" -ge 0 ] 2>/dev/null; then
      # A MEASURED age at or under the threshold — the only shape that proves
      # a delivered write.
      ANALYTICS_FRESH=1
    fi
  elif [ "$ANALYTICS_AGE_PRESENT" = "0" ] && [ -n "$ANALYTICS_UPTIME_INT" ] \
       && [ "$ANALYTICS_UPTIME_INT" -gt "$ANALYTICS_THRESHOLD_INT" ] 2>/dev/null; then
    # No deliverED write SINCE BOOT (the age is genuinely ABSENT), and the
    # process is past the threshold — not a cold start. This is the "the
    # emitter never ran" arm.
    ANALYTICS_SILENT=1
  fi
  if [ "$ANALYTICS_SILENT" = "1" ]; then
    log "analytics sink silent (age=${ANALYTICS_AGE_S}s uptime=${ANALYTICS_UPTIME_S}s attempts=${ANALYTICS_ATTEMPTS} > ${ANALYTICS_THRESHOLD_S}s) — filing ANALYTICS_SINK_DEGRADED (job red)"
    file_alert ANALYTICS_SINK_DEGRADED "[DR] ANALYTICS_SINK_DEGRADED — no analytics write delivered" \
      "The /status analytics heartbeat has not advanced for longer than the app's own Period+Grace threshold (threshold=${ANALYTICS_THRESHOLD_S}s = 3x the canary period; age=${ANALYTICS_AGE_S}s; uptime=${ANALYTICS_UPTIME_S}s; canary_attempts=${ANALYTICS_ATTEMPTS}; configured=${ANALYTICS_CONFIGURED}). Either the sink is not being written to at all (the emitter never runs, or _track_analytics_event regressed to a bare return) or every write is failing. Treat as a SINK OUTAGE, not a DR outage: check the Fly secrets SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY and the Supabase project status / RLS on analytics_events; check the app log for 'analytics sink degraded'. If canary_attempts is 0 while uptime exceeds the threshold, the CANARY never ran (a lost heartbeat task or a loop that never started) — the instrument is dead, not the sink. If canary_attempts is NON-zero but no write landed, the canary RAN and nothing was delivered: a saturated/refused telemetry-pool offload, a real sink outage, or a half-configured env. This same kind also covers a write that degrades (see the runbook). Runbook: docs/ops/registry-backup-dr.md" ""
  elif [ "$ANALYTICS_FRESH" = "1" ]; then
    resolve_global ANALYTICS_SINK_DEGRADED "Resolved — the app delivered an analytics write within its Period+Grace threshold (age=${ANALYTICS_AGE_S}s <= ${ANALYTICS_THRESHOLD_S}s)."
  else
    # #3944 (bug-scan P1): a NON-SILENT but UNESTABLISHED heartbeat is NOT
    # fresh. Three shapes land here and none may resolve: a cold start (no
    # delivery yet, uptime under the threshold); a genuinely unmeasurable age
    # (present but not comparable); and an unmeasurable/malformed block.
    # Resolving on any of them would close — and delete the dedup object of — a
    # genuinely open incident with NO evidence of a delivered write; on a
    # crash-looping deploy (which never reaches its first write) every hourly
    # run would re-resolve it, keeping the absence alarm permanently silent on
    # exactly the failure it exists to catch. Resolve ONLY on a measured age.
    log "analytics heartbeat not established (age=${ANALYTICS_AGE_S}s uptime=${ANALYTICS_UPTIME_S}s) — leaving ANALYTICS_SINK_DEGRADED unchanged"
  fi
else
  log "analytics heartbeat unknown/unconfigured (configured=${ANALYTICS_CONFIGURED} intended=${ANALYTICS_INTENDED}) — leaving ANALYTICS_SINK_DEGRADED unchanged"
fi

# ── 1d. the app-side ALERT PATH (#3412) — NOT gated on the sweep switch ─────
# #3033 left ALERTER_DOWN writer-less because no app-side health signal existed;
# #3412 is that signal. When the app's GitHub SEARCH fails, `_become_filer`
# DEFERS the filing (#3029: a failed search is not "no incident") and logs at
# ERROR — so a persistent search failure (its ~30 req/min quota exhausting under
# a per-graph incident burst) leaves the whole app-side alert path DEAF while
# every heartbeat stays perfectly healthy. The app records each deferral and
# publishes it as `.alert_deferred`; this arm is the reader that files.
#
# Runs BEFORE the enabled gate for the #3820 D5a reason (the analytics arm's
# precedent): a deliberate backups pause must not be able to hide a dead alert
# channel — a paused deployment still wants to page when something else breaks.
#
# ⛔ An ABSENT block or an UNMEASURED age (`age_s: null` — no deferral since boot,
# which includes every freshly deployed process) never FILES. Neither is evidence
# that the path recovered, so neither can manufacture an incident: the app
# publishes a last-DEFERRAL stamp, so "no deferrals" cannot be distinguished from
# "no filing was attempted".
#
# ⚠️ An UNUSABLE window is deliberately NOT in that set, and reading the three
# shapes as one invariant is how the fallback below gets deleted as dead code:
# `window_s` null/0/non-numeric falls back to the driver's own
# ALERT_DEFERRED_WINDOW_MIN and the arm then FILES OR RESOLVES on the measured
# age (a window of 0 must not read as "never degraded"), disclosing the
# substitution in the body. Only an absent block or an unmeasurable AGE is inert.
#
# The RESOLVE arm has exactly TWO extensions, and they are the only two: a measured
# age older than window + one observation cycle, and a process that has been up
# longer than that bound having deferred NOTHING (`count: 0`, `age_s: null`).
# `absent` and `unknown` resolve nothing, ever.
# `now - last DEFERRAL`, so `age_s > bound` says "nothing has been deferred for
# three watcher polls AND one full driver run" — which is this signal's only
# recovery measurement, not a claim that a search succeeded.
#
# ⚠️ The bound is window + ONE OBSERVATION CYCLE (`ALERT_DEFERRED_OBSERVATION_S`),
# not the window alone. This driver OBSERVES the block once per RUN, and the
# sweep's own incidents are filed AFTER this arm has read `/status`
# (`POST /backups/sweep` is a later step of the same run), so a deferral emitted
# by the sweep is first seen a full run interval later — at an age of roughly
# `interval - sweep offset`. The workflow measures the server-side sweep at
# ~19-34 min, which lands that age at ~26-41 min: it straddles the app's 30 min
# window and, on a fast sweep, EXCEEDS it — and read against the window alone the
# arm then took the RESOLVE branch, which no-ops when nothing is open, so an
# ALERTER_DOWN for a sweep-only kind could never be FILED at all (#15957 review
# P1). A bound may delay a CLEAR, never the alert (#3146).
# ⛔ Do NOT "fix" that with a success stamp recorded on the app side: the success
# path is only reached while an incident is being filed, so such a stamp ages out
# in exactly the same quiet window and would strand ALERTER_DOWN OPEN forever —
# an inert enforcer in place of a bounded measurement (#15957 review).
# ⛔ THREE shapes, deliberately distinguished (#15957 review): `absent` (no
# block), `null` (the app's own "no deferral since boot") and `unknown` (an age
# this driver cannot measure — a PRESENT value it cannot parse, OR a MISSING
# `age_s` key; schema drift of either kind). The sibling analytics
# arm above states the rule explicitly — *a shape we cannot compare is NOT the
# same state as an ABSENT age* — and collapsing them here made a drifted
# `age_s` ("120", or an exponent form) leave this instrument permanently inert
# while the log read exactly like a healthy fresh deploy: the silent-inertness
# class #3033 exists to end. The MESSAGE distinguishes them, and so does the
# DECISION: `absent` and `unknown` never resolve; `null` resolves only in the
# `count: 0` + uptime-past-the-bound shape (see the arm).
# ⛔ `has("age_s")` is load-bearing: `.alert_deferred.age_s` is `null` BOTH when
# the key is explicitly null and when it is MISSING, so without it a block whose
# key was dropped or renamed (`age_seconds`) classified as the app's own "no
# deferral since boot" — and then closed a live incident on the shape that proves
# the block is not the app's (#15957 review). A missing key is `unknown`.
ALERT_DEFERRED_AGE_S="$(printf '%s' "$STATUS" | jq -r 'if (.alert_deferred|type) != "object" then "absent" elif (.alert_deferred|has("age_s")|not) then "unknown" elif (.alert_deferred.age_s|type) == "number" then (.alert_deferred.age_s|tostring) elif (.alert_deferred.age_s) == null then "null" else "unknown" end' 2>/dev/null || echo absent)"
ALERT_DEFERRED_WINDOW_S="$(printf '%s' "$STATUS" | jq -r 'if (.alert_deferred.window_s|type)=="number" then (.alert_deferred.window_s|tostring) else "null" end' 2>/dev/null || echo null)"
ALERT_DEFERRED_COUNT="$(printf '%s' "$STATUS" | jq -r 'if (.alert_deferred.count|type)=="number" then (.alert_deferred.count|tostring) else "unknown" end' 2>/dev/null || echo unknown)"
# `uptime_s` disambiguates `age_s: null` — see the resolve arm at the end of §1d.
ALERT_DEFERRED_UPTIME_S="$(printf '%s' "$STATUS" | jq -r 'if (.alert_deferred.uptime_s|type)=="number" then (.alert_deferred.uptime_s|tostring) else "null" end' 2>/dev/null || echo null)"
ALERT_DEFERRED_LAST_ERROR="$(redact "$(printf '%s' "$STATUS" | jq -r 'if (.alert_deferred.last_error|type)=="string" then .alert_deferred.last_error else "unknown" end' 2>/dev/null || echo unknown)")"
# The NUMERIC discriminator, and the reason it exists (#15957 review): the app
# wraps EVERY GitHub failure into one exception type, so `last_error` publishes
# the SAME string for an expired PAT (401), a quota (403/429) and a transport
# fault (0). Keying the triage on the type name told an operator to choose
# between two branches it cannot distinguish.
ALERT_DEFERRED_LAST_ERROR_STATUS="$(printf '%s' "$STATUS" | jq -r 'if (.alert_deferred.last_error_status|type)=="number" then (.alert_deferred.last_error_status|tostring) else "unknown" end' 2>/dev/null || echo unknown)"
case "$ALERT_DEFERRED_LAST_ERROR_STATUS" in ''|*[!0-9]*) ALERT_DEFERRED_LAST_ERROR_STATUS=unknown ;; esac
# `last_at` is interpolated STRAIGHT into the filed body, so it takes the same
# type-check every other published field takes plus `redact` — the raw blob below
# does not cover it. Today the app writes an ISO stamp; a rolling-deploy revision,
# a proxy or an error body shaped as JSON is not assumed to.
ALERT_DEFERRED_LAST_AT="$(redact "$(printf '%s' "$STATUS" | jq -r 'if (.alert_deferred.last_at|type)=="string" then .alert_deferred.last_at else "unknown" end' 2>/dev/null || echo unknown)")"
# The block is PUBLISHED into a public issue body, so it takes the same redaction
# the other published blobs do. Belt and braces as of this writing — every field
# is an app-generated name or a number — and it keeps that true if one ever
# becomes free text.
ALERT_DEFERRED_SAFE="$(redact "$(printf '%s' "$STATUS" | jq -c '.alert_deferred // null' 2>/dev/null || echo null)")"
# Integer second counts by the analytics arm's rules: a fractional value is
# TRUNCATED (never rounded up into a false stale reading) and an absurd-length
# digit string is treated as unmeasurable rather than fed to `[ -le ]`.
ALERT_DEFERRED_AGE_INT=""
case "$ALERT_DEFERRED_AGE_S" in
  absent|null|unknown) ;;
  *) case "$ALERT_DEFERRED_AGE_S" in
       ''|*[!0-9.]*|*.*.*) ;;
       *) ALERT_DEFERRED_AGE_INT="${ALERT_DEFERRED_AGE_S%%.*}"
          [ "${#ALERT_DEFERRED_AGE_INT}" -le 18 ] || ALERT_DEFERRED_AGE_INT="" ;;
     esac ;;
esac
ALERT_DEFERRED_WINDOW_INT=""
case "$ALERT_DEFERRED_WINDOW_S" in
  null) ;;
  *) case "$ALERT_DEFERRED_WINDOW_S" in
       ''|*[!0-9.]*|*.*.*) ;;
       *) ALERT_DEFERRED_WINDOW_INT="${ALERT_DEFERRED_WINDOW_S%%.*}"
          [ "${#ALERT_DEFERRED_WINDOW_INT}" -le 18 ] || ALERT_DEFERRED_WINDOW_INT="" ;;
     esac ;;
esac
ALERT_DEFERRED_UPTIME_INT=""
case "$ALERT_DEFERRED_UPTIME_S" in
  null) ;;
  *) case "$ALERT_DEFERRED_UPTIME_S" in
       ''|*[!0-9.]*|*.*.*) ;;
       *) ALERT_DEFERRED_UPTIME_INT="${ALERT_DEFERRED_UPTIME_S%%.*}"
          [ "${#ALERT_DEFERRED_UPTIME_INT}" -le 18 ] || ALERT_DEFERRED_UPTIME_INT="" ;;
     esac ;;
esac
ALERT_DEFERRED_WINDOW_NOTE=""
if [ -z "$ALERT_DEFERRED_WINDOW_INT" ] || [ "$ALERT_DEFERRED_WINDOW_INT" -le 0 ]; then
  # The app OWNS the window (published beside the counters so the two cannot
  # drift), but a window of 0 or an absent one means "never degraded" — a
  # fail-OPEN reading of a channel that just told us it is deaf. Fall back to
  # this driver's own bound and SAY SO in the body.
  ALERT_DEFERRED_WINDOW_INT="${ALERT_DEFERRED_WINDOW_MIN:-30}"
  case "$ALERT_DEFERRED_WINDOW_INT" in ''|*[!0-9]*) ALERT_DEFERRED_WINDOW_INT=30 ;; esac
  # ⛔ A LEADING ZERO MAKES `$(( ))` READ THE KNOB AS OCTAL, and "08" is a hard
  # ERROR — under this driver's `set -euo pipefail` it ABORTS the run before the
  # sweep, rather than "leaving the string in place" (measured: `set -e; x=$(( 08
  # * 60 ))` exits 1 and the following statement never runs; an earlier version
  # of this comment claimed a fall-through and a resolved incident, which bash
  # does not do). "030" is the other half and it IS silent: it becomes 24
  # minutes. Both are the fail-CLOSED/FAIL-OPEN pair this arm must not have, so
  # strip the zeros — this driver's own minute-knob idiom, see WATCHER_STALE_MIN
  # — and length-cap BEFORE the multiply, so the multiply can only ever see a
  # bounded decimal.
  ALERT_DEFERRED_WINDOW_INT="${ALERT_DEFERRED_WINDOW_INT#"${ALERT_DEFERRED_WINDOW_INT%%[!0]*}"}"
  [ -n "$ALERT_DEFERRED_WINDOW_INT" ] || ALERT_DEFERRED_WINDOW_INT=0
  [ "${#ALERT_DEFERRED_WINDOW_INT}" -le 6 ] || ALERT_DEFERRED_WINDOW_INT=0
  [ "$ALERT_DEFERRED_WINDOW_INT" -gt 0 ] || ALERT_DEFERRED_WINDOW_INT=30
  ALERT_DEFERRED_WINDOW_INT=$(( ALERT_DEFERRED_WINDOW_INT * 60 ))
  ALERT_DEFERRED_WINDOW_NOTE=" — the app published window_s=${ALERT_DEFERRED_WINDOW_S}, which is not a usable window, so the driver's own ${ALERT_DEFERRED_WINDOW_INT}s bound applies"
fi
#: How long this driver needs to OBSERVE the block again — see the arm comment
#: above. ⛔ It tracks this driver's SCHEDULE (`cron: '17 * * * *'` in
#: `.github/workflows/registry-backup-cron.yml`, hourly); the harness pins that
#: pair, so changing the schedule without this number reds a test instead of
#: silently tightening the bound.
ALERT_DEFERRED_OBSERVATION_S=3600
ALERT_DEFERRED_BOUND_INT=$(( ALERT_DEFERRED_WINDOW_INT + ALERT_DEFERRED_OBSERVATION_S ))
# The triage sentence is chosen from the STATUS CODE, never from the type name —
# see the extraction above. `unknown` says so rather than guessing.
case "$ALERT_DEFERRED_LAST_ERROR_STATUS" in
  401) ALERT_DEFERRED_TRIAGE="HTTP 401 UNAUTHORIZED — \`DR_ISSUES_PAT\` expired or was revoked: mint a new token with \`issues: write\` and search scope. This also stops filing AND closing, so no incident of any kind is reaching GitHub." ;;
  403) ALERT_DEFERRED_TRIAGE="HTTP 403 FORBIDDEN — ambiguous on GitHub by design: it is EITHER the search API's ~30 req/min budget exhausting under a filing burst (in which case a REAL incident is already in progress and unreported) OR a \`DR_ISSUES_PAT\` that has lost a scope. Check whether a burst is in progress before choosing; re-minting the token is the other branch." ;;
  404) ALERT_DEFERRED_TRIAGE="HTTP 404 NOT FOUND — \`GH_REPO\`/the search scope points at a repository the credential cannot see: check the repo slug and the token's repository access." ;;
  429) ALERT_DEFERRED_TRIAGE="HTTP 429 — the search API's ~30 req/min budget is exhausting under a filing burst, so a REAL incident is already in progress and unreported: look for it while the budget recovers." ;;
  0) ALERT_DEFERRED_TRIAGE="transport failure (no HTTP status) — the API was never reached, so neither the token nor the quota is implicated: check egress/DNS from the app before touching credentials." ;;
  unknown) ALERT_DEFERRED_TRIAGE="the app published no numeric status, so this fault is not an HTTP one (or the app predates \`.last_error_status\`): read the exception TYPE below, and the app's own ERROR log line, which is where the code appears." ;;
  *) ALERT_DEFERRED_TRIAGE="HTTP ${ALERT_DEFERRED_LAST_ERROR_STATUS} — read the exception TYPE below and the app's own ERROR log line for the code-specific cause." ;;
esac
if [ -n "$ALERT_DEFERRED_AGE_INT" ]; then
  # TWO probes, not one (#15957 review, the analytics arm's rule above): the
  # comparison must be observed to have SUCCEEDED before it decides anything, and
  # a comparison ERROR must never fall into the resolve arm. Both operands are
  # digit-validated above, so this is the backstop, not the common path.
  if [ "$ALERT_DEFERRED_AGE_INT" -le "$ALERT_DEFERRED_BOUND_INT" ]; then
    log "alert path DEFERRED a filing ${ALERT_DEFERRED_AGE_INT}s ago (window ${ALERT_DEFERRED_WINDOW_INT}s + ${ALERT_DEFERRED_OBSERVATION_S}s observation cycle, count=${ALERT_DEFERRED_COUNT}) — filing ALERTER_DOWN (job red)"
    # ⛔ The paragraphs are built with `$'\n\n'` SEGMENTS, not `\n\n` inside the
    # double-quoted text: a double-quoted bash string does not expand `\n` (only
    # `$`, backtick, `"`, `\` and a real newline are escapes there), so the body
    # reached `jq` as the two literal characters `\` `n` and the filed issue
    # rendered as ONE line with visible backslash-n — the triage doc an operator
    # reads mid-outage (#15957 review). The other bodies in this driver either
    # avoid newlines or go through `printf`, which does expand them.
    file_alert ALERTER_DOWN "[DR] ALERTER_DOWN — the app's alert path deferred filing" \
      "The app DEFERRED an incident filing ${ALERT_DEFERRED_AGE_INT}s ago — inside its own ${ALERT_DEFERRED_WINDOW_INT}s degraded window, or within the ${ALERT_DEFERRED_OBSERVATION_S}s this driver needs to observe the block again — and has deferred ${ALERT_DEFERRED_COUNT} time(s) since it started (last at ${ALERT_DEFERRED_LAST_AT})${ALERT_DEFERRED_WINDOW_NOTE}."$'\n\n'"**What this means: the app cannot file its own alerts.** \`_become_filer\` defers when its GitHub SEARCH fails (#3029: a failed search is not \"no incident\") **or when the CREATE it needs is refused** (a search can succeed while every write 403s), so every app-side incident — STALE, NEVER_BACKED_UP, DATA_LOSS_CANDIDATE, P0_GUARD_FAIL — is currently SILENT. A backup failure will not page while this is open, and the watcher/driver heartbeats stay healthy throughout: the channel is dead, not the pipeline."$'\n\n'"**Triage:** read \`last_error_status\` on \`/status.alert_deferred\`: ${ALERT_DEFERRED_TRIAGE} The exception TYPE is \`${ALERT_DEFERRED_LAST_ERROR}\`. The deferral retries on every poll, so nothing is permanently lost — but nothing is REPORTED until this clears."$'\n\n'"Raw block: \`${ALERT_DEFERRED_SAFE}\`"$'\n\n'"Runbook: docs/ops/registry-backup-dr.md" ""
  elif [ "$ALERT_DEFERRED_AGE_INT" -gt "$ALERT_DEFERRED_BOUND_INT" ] 2>/dev/null; then
    resolve_global ALERTER_DOWN "Resolved — no deferred filing within the app's ${ALERT_DEFERRED_WINDOW_INT}s window plus one ${ALERT_DEFERRED_OBSERVATION_S}s observation cycle (last deferral ${ALERT_DEFERRED_AGE_INT}s ago, count=${ALERT_DEFERRED_COUNT})."
  else
    log "alert path age/bound NOT COMPARABLE (age=${ALERT_DEFERRED_AGE_INT} bound=${ALERT_DEFERRED_BOUND_INT}) — leaving ALERTER_DOWN unchanged"
  fi
else
  # No deferral since this process booted. That is UNMEASURED for the FILE
  # direction — an older app during a rolling deploy carries no block, and a
  # freshly started process has not tried to file yet — so it must never
  # GENERATE an incident.
  #
  # ⚠️ But it is also exactly what a HEALTHY process reports for ever, and the
  # counters are per-PROCESS (`Dockerfile.hosted` runs one uvicorn with no
  # `--workers`, and `deploy-hosted.yml` redeploys on every push touching
  # `tortoise/**`). So a deploy that lands WHILE ALERTER_DOWN is open wipes the
  # counters, and with no age to age out the incident would be stranded OPEN
  # permanently — alert rot, against this runbook's own rule that every kind
  # must have a resolution path. The next genuine deafness would then be ADOPTED
  # by `file_alert` rather than filed, and the adopt path sends no Telegram, so
  # the human channel would be silent for that episode.
  #
  # UPTIME is the discriminator: a process up longer than window + one
  # observation cycle that has deferred NOTHING has had a full cycle in which it
  # filed nothing. A crash-looping process never reaches the bound, so it never
  # clears anything (which is why the app publishes `uptime_s` rather than the
  # driver guessing from wall-clock age).
  #
  # ⛔ `count` takes the SAME digit/truncation path as `age_s`/`window_s`/
  # `uptime_s` below (#15957 review): it was the one numeric field compared as a
  # raw STRING, so a drifted rendering (`0.0`, or `"0"`) never matched `= "0"`
  # and this escape hatch — the ONLY clear available on a null-age shape — went
  # permanently inert, which is the alert-rot direction the arm exists to close.
  # An unparseable count normalises to EMPTY, which cannot resolve: fail-closed.
  ALERT_DEFERRED_COUNT_INT=""
  case "$ALERT_DEFERRED_COUNT" in
    ''|*[!0-9.]*|*.*.*) ;;
    *) ALERT_DEFERRED_COUNT_INT="${ALERT_DEFERRED_COUNT%%.*}"
       [ "${#ALERT_DEFERRED_COUNT_INT}" -le 18 ] || ALERT_DEFERRED_COUNT_INT="" ;;
  esac
  # ⛔ And this arm is for `age_s: null` ONLY — the app's own "no deferral since
  # boot". `unknown` (an age this driver cannot measure: a PRESENT value it cannot
  # parse — schema drift, a rewritten block, a proxy error body shaped as JSON —
  # OR a MISSING key) must NOT enter it. Doing
  # so CLOSES a live incident and deletes its dedup sentinel on a shape that just
  # proved the channel is not reporting normally, and the alert then flips ✅/🚨
  # every run. It is the rule the analytics arm above states: a
  # present-but-unmeasurable measurement is not an absent one.
  # Measured before this gate existed: `age_s:"abc"`, `count:0`, `uptime:7200`
  # closed the incident (#15957 review).
  if [ "$ALERT_DEFERRED_AGE_S" = "null" ] \
     && [ -n "$ALERT_DEFERRED_COUNT_INT" ] && [ "$ALERT_DEFERRED_COUNT_INT" -eq 0 ] 2>/dev/null \
     && [ -n "$ALERT_DEFERRED_UPTIME_INT" ] \
     && [ "$ALERT_DEFERRED_UPTIME_INT" -gt "$ALERT_DEFERRED_BOUND_INT" ] 2>/dev/null; then
    resolve_global ALERTER_DOWN "Resolved — the app has deferred nothing in ${ALERT_DEFERRED_UPTIME_INT}s of uptime, longer than its ${ALERT_DEFERRED_WINDOW_INT}s window plus one ${ALERT_DEFERRED_OBSERVATION_S}s observation cycle, so its alert path has been filing normally since it started."
  else
    log "alert path NOT MEASURED (age_s=${ALERT_DEFERRED_AGE_S} count=${ALERT_DEFERRED_COUNT} uptime_s=${ALERT_DEFERRED_UPTIME_S}) — leaving ALERTER_DOWN unchanged"
  fi
fi

if [ "$ENABLED" != "true" ]; then
  # #2796: enabled:false conflates four states. Only a genuine deliberate
  # pause (no config error, no storage error, fresh pool) may exit silently.
  if [ -n "$CONFIG_ERR" ]; then
    log "kill-switch is NOT an operator decision — config_error is set; filing SWEEP_CONFIG_ERROR (job red)"
    file_alert SWEEP_CONFIG_ERROR "[DR] SWEEP_CONFIG_ERROR — backups off, config broken" \
      "enabled=false with config_error: ${CONFIG_ERR_SAFE}. The sweep flag says 'run' but load_config() raised, so nothing can be written. Fix the Fly secret/config (runbook: docs/ops/registry-backup-dr.md §REGISTRY_STREAM_KEY), then re-run." ""
    fail "sweep disabled by a configuration error: ${CONFIG_ERR_SAFE}"
    exit 1
  fi
  # Config is readable again (config_error is null here) — clear the incident.
  resolve_global SWEEP_CONFIG_ERROR "Resolved — load_config() no longer raises."
  if [ -n "$STORAGE_ERR" ]; then
    log "status reports a storage error — filing R2_UNLISTABLE (not a kill-switch)"
    file_alert R2_UNLISTABLE "[DR] R2_UNLISTABLE — app storage unavailable" "status.storage_error: $STORAGE_ERR_SAFE" ""
    fail "backups disabled by a storage error: ${STORAGE_ERR_SAFE}"
    exit 1
  fi
  if [ "$POOL_STALE" = "1" ]; then
    # #14981 review round-14 F3: EVERY condition that can set `POOL_STALE` is
    # gated on `org_scoped = 1` (the age arm, the no-archive arm, and the
    # unparseable-stamp arm), so this finding can only come from a DR-covered
    # prefix — yet the body named `${R2_TEAM_COUNT} team prefix(es)`, the WHOLE
    # measured pool. On this PR's own measured shape (77 measured, >= 49
    # excluded) that overstates the population ~2.75x, and it is the same
    # "report a population wider than the one the verdict came from" class the
    # scoping change closes everywhere else. Name the population the arm
    # actually judges, and keep the excluded count in the sentence so the total
    # is never silently short of the R2 prefix count.
    # #15104: the DEPARTED population is not part of the population this verdict
    # is drawn from either — nothing can ever write those prefixes, so they can
    # never contribute the >240m reading. Subtracting only `SCOPED_OUT_COUNT`
    # republished the #14981 round-14 F3 defect ("a population wider than the one
    # the verdict came from") one class over: on the measured shape (2 live + 63
    # departed, no `not_eligible` keys) it named 65 prefixes for a verdict drawn
    # from 2.
    if [ "$SCOPE_TRUSTED" = "1" ] && { [ "${SCOPED_OUT_COUNT:-0}" -gt 0 ] || [ "${DEPARTED_OUT_COUNT:-0}" -gt 0 ]; }; then
      # #15104 review P3: same provenance rule as the POOL_LIST_NOTE sentence —
      # a carried population must not be published as a measured one.
      DEPARTED_CLAUSE="${DEPARTED_OUT_COUNT} have no control-plane row and are not asserted either"
      [ "${DEPARTED_CARRIED:-}" = "1" ] && DEPARTED_CLAUSE="${DEPARTED_OUT_COUNT} are CARRIED as having no control-plane row (this run's census could not certify them) and are not asserted either"
      SWEEP_OFF_POPULATION="$(( R2_TEAM_COUNT - SCOPED_OUT_COUNT - DEPARTED_OUT_COUNT )) team prefix(es) inside the sweep's eligible set (${SCOPED_OUT_COUNT} more are outside it, not DR-covered and not asserted; ${DEPARTED_CLAUSE})"
    else
      SWEEP_OFF_POPULATION="${R2_TEAM_COUNT} team prefix(es)"
    fi
    log "kill-switch while the R2 pool is stale (oldest > ${DRIVER_DOWN_MIN}m) — filing SWEEP_OFF_STALE (job red)"
    file_alert SWEEP_OFF_STALE "[DR] SWEEP_OFF_STALE — backups off and the pool is stale" \
      "enabled=false with no config_error, but the direct-R2 leg found a default archive older than ${DRIVER_DOWN_MIN}m (or a team with none at all) among ${SWEEP_OFF_POPULATION}. An intentional pause must not let the pool decay unnoticed: re-enable backups or declare a bounded pause." ""
    fail "backups disabled while the R2 pool is stale (> ${DRIVER_DOWN_MIN}m)"
    exit 1
  fi
  # Only a MEASURED-fresh pool may be read as a deliberate pause (review
  # R5/Agent1): an unmeasurable pool is not evidence of freshness, and an
  # unverifiable pool while off is exactly the "broken monitoring stays green"
  # class.
  if [ "$R2_LIST_OK" != "1" ]; then
    log "kill-switch off and the R2 pool cannot be measured — a deliberate pause cannot be confirmed; filing SWEEP_OFF_STALE (job red)"
    file_alert SWEEP_OFF_STALE "[DR] SWEEP_OFF_STALE — backups off, pool unverifiable" \
      "enabled=false with no config_error, but the R2 pool listing failed (R2_OK=${R2_OK}, R2_LIST_OK=0): pool freshness cannot be established, so this is NOT a confirmed deliberate pause. Check the R2 access key's ListObjects permission." ""
    fail "backups disabled and the R2 pool cannot be measured"
    exit 1
  fi
  resolve_global SWEEP_OFF_STALE "Resolved — the R2 pool is measured fresh."
  # Review P2 (guidance): the app-storage R2_UNLISTABLE can only be filed from a
  # disabled path, so without this it would stay open (and its 412 dedup object
  # would swallow the next real recurrence) even after storage recovered.
  # #3147: this is the LISTING tier (driver-owned) — the evidence is the
  # WHOLE-POOL measurement, so the preflight AND the listing must both be clean.
  # R2_DOWN (the watcher-owned reachability tier) is deliberately NOT resolved
  # here: `resolve_global` refuses a watcher-owned kind, and the driver's
  # passing preflight is not the watcher's evidence anyway.
  if [ "$R2_OK" = "1" ] && [ -z "$STORAGE_ERR" ] && [ "$R2_LIST_OK" = "1" ]; then
    resolve_global R2_UNLISTABLE "Resolved — the storage answered and the whole pool was measured (R2 preflight + listing OK, storage_error clear)."
  fi
  log "kill-switch: backups deliberately disabled (measured-fresh pool) — skipping"
  finish
fi

# ── 1b. storage error while ENABLED (review P3) ────────────────────────────
# `storage_error` was only filed from the disabled path; an enabled run that
# still reports one is the same broken storage (the sweep is about to fail), so
# surface it here too. §6 must not self-heal it while it is set.
if [ -n "$STORAGE_ERR" ]; then
  log "status reports a storage error while enabled — filing R2_UNLISTABLE (job red)"
  file_alert R2_UNLISTABLE "[DR] R2_UNLISTABLE — app storage unavailable" "status.storage_error: $STORAGE_ERR_SAFE" ""
fi

# ── 2. watcher supervision (WATCHER_DOWN when the daemon is dead) ────────────
# #2843: `.watcher.running // true` is dead — jq's `//` treats a boolean
# false as empty, so a watcher reporting running=false was read as running.
# Review R2b/Agent1: a MISSING/malformed `.watcher` block must not count as
# fresh either (unknown ≠ fresh) — it is measured only with a real boolean.
WATCHER_MEASURED="$(printf '%s' "$STATUS" | jq -r 'if (.watcher.running|type)=="boolean" then "1" else "0" end' 2>/dev/null || echo 0)"
WATCHER_RUNNING="$(printf '%s' "$STATUS" | jq -r 'if (.watcher.running|type)=="boolean" then (.watcher.running|tostring) else "unknown" end' 2>/dev/null || echo unknown)"
WATCHER_AGE="$(printf '%s' "$STATUS" | jq -r 'if (.watcher.age_minutes|type)=="number" then (.watcher.age_minutes|tostring) else "unknown" end' 2>/dev/null || echo unknown)"
# #14981 review round 14, F2: the age the §2 tests COMPARE must be the `|floor`ed
# one, because the scope gate compares `(.watcher.age_minutes|floor)`. Reading the
# raw value here was not a cosmetic difference: `${WATCHER_AGE%.*}` TRUNCATES
# TOWARD ZERO, so a future-dated `-5.5` became `-5`, `[ "-5" -lt -5 ]` was FALSE,
# and §2 filed nothing while the scope gate's `|floor` refused (`-6 < -5`). One
# `/status` stamp, two opposite verdicts, and the silence was on the ALERTING leg —
# the direction this driver must never take (measured: `[ "-5" -lt -5 ]` → rc 1;
# `jq -n --argjson a -5.5 '($a|floor) < -5'` → true). Flooring here leaves the
# positive side untouched (floor == trunc there, so the (30, 31) agreement the
# scope gate pinned in round 9 still holds) and closes the negative band.
# `WATCHER_AGE` itself stays RAW for the log/body, so an operator still sees the
# value the app published rather than a rounded one.
WATCHER_AGE_FLOOR="$(printf '%s' "$STATUS" | jq -r 'if (.watcher.age_minutes|type)=="number" then (.watcher.age_minutes|floor|tostring) else "unknown" end' 2>/dev/null || echo unknown)"
WATCHER_STALE=0
if [ "$WATCHER_MEASURED" = "1" ]; then
  watcher_bad=0
  [ "$WATCHER_RUNNING" != "true" ] && watcher_bad=1
  if [ "$WATCHER_AGE_FLOOR" != "unknown" ] && { [ "$WATCHER_AGE_FLOOR" -gt "$WATCHER_STALE_MIN" ] 2>/dev/null || [ "$WATCHER_AGE_FLOOR" -lt -5 ] 2>/dev/null; }; then
    watcher_bad=1
  fi
  if [ "$watcher_bad" = "1" ]; then
    WATCHER_STALE=1
    log "watcher heartbeat stale (running=$WATCHER_RUNNING age=${WATCHER_AGE}m) — filing WATCHER_DOWN"
    file_alert WATCHER_DOWN "[DR] WATCHER_DOWN — staleness daemon dead" \
      "The in-process watcher is not reporting (running=$WATCHER_RUNNING, age=${WATCHER_AGE}m). Check app logs." ""
  fi
else
  log "watcher block missing/malformed in /status — cannot assess the watcher; leaving WATCHER_DOWN unchanged"
fi

# ── 3. run the sweep ────────────────────────────────────────────────────────
# curl's own exit code is captured, because a TIMEOUT leaves $RUN EMPTY and an
# empty body is not the same event as an error body. `jq -r '.status // "error"'`
# on ABSENT input prints nothing and exits 0 (the `// "error"` default fires
# only for a present-but-null field), so without this a timeout produced
# RUN_STATUS="" and fell through to the `*)` arm — which files "the sweep backed
# up no team" while the sweep, server-side, has NOT stopped (uvicorn's
# h11 connection_lost only marks the cycle disconnected, and the exempt route
# has no server-side ceiling). Name the shape instead of letting it masquerade.
RUN=""
CURL_RC=0
# #5028: time the call. "driver_timeout" alone hid a 600s-vs-260s inversion —
# the elapsed seconds make budget exhaustion self-evident.
SWEEP_START="$(date +%s)"
SWEEP_TIMEOUT_S="${SWEEP_TIMEOUT_S:-1500}"
# #10234 review P2 (round 3): bound the WIDTH as well as the range, and keep the
# non-numeric test FIRST — `[ a -gt b ]` returns 2 on a non-numeric or overflowing
# operand, which is false under `if`, so a range test alone silently passes a
# 20-digit value (curl then rejects it with rc=2 and it is misreported as a
# transport fault of the backup pipeline). Four digits cannot overflow and covers
# the whole accepted range.
case "$SWEEP_TIMEOUT_S" in
  ''|*[!0-9]*)
    fail "SWEEP_TIMEOUT_S must be whole seconds, got '${SWEEP_TIMEOUT_S}'"
    exit 1 ;;
esac
if [ "${#SWEEP_TIMEOUT_S}" -gt 4 ] \
   || [ "$SWEEP_TIMEOUT_S" -lt 60 ] || [ "$SWEEP_TIMEOUT_S" -gt 1800 ]; then
  fail "SWEEP_TIMEOUT_S must be between 60 and 1800 seconds (the job ceiling is 45 min and the sweep's ride-alongs and listings need the rest), got '${SWEEP_TIMEOUT_S}'"
  exit 1
fi
# Strip leading zeros before arithmetic: bash parses a leading-zero integer as
# OCTAL in `$(( … ))` (0900 is invalid, 0060 becomes 48).
SWEEP_TIMEOUT_S="${SWEEP_TIMEOUT_S#"${SWEEP_TIMEOUT_S%%[!0]*}"}"
SWEEP_TIMEOUT_S="${SWEEP_TIMEOUT_S:-0}"
# #17259: the sweep is a long-running request (~10-15 min) and an app deploy
# restarts the single machine mid-flight, which cancels the request (plain 500 /
# empty body). Retry the idempotent POST inside the SAME total budget so a
# transient restart does not fabricate SWEEP_NO_COVERAGE; a final failure still
# classifies/fails closed exactly as before. Never retry our own rc=28 timeout or
# a readable app report (including error).
SWEEP_BUDGET_S="$SWEEP_TIMEOUT_S"
SWEEP_DEADLINE=$(( SWEEP_START + SWEEP_BUDGET_S ))
SWEEP_MAX_ATTEMPTS="${SWEEP_MAX_ATTEMPTS:-4}"
case "$SWEEP_MAX_ATTEMPTS" in ''|*[!0-9]*) SWEEP_MAX_ATTEMPTS=4 ;; esac
SWEEP_MAX_ATTEMPTS="${SWEEP_MAX_ATTEMPTS#"${SWEEP_MAX_ATTEMPTS%%[!0]*}"}"
SWEEP_MAX_ATTEMPTS="${SWEEP_MAX_ATTEMPTS:-0}"
if [ "${#SWEEP_MAX_ATTEMPTS}" -gt 2 ] \
   || [ "$SWEEP_MAX_ATTEMPTS" -lt 1 ] || [ "$SWEEP_MAX_ATTEMPTS" -gt 10 ]; then
  SWEEP_MAX_ATTEMPTS=4
fi
SWEEP_RETRY_DELAY_S="${SWEEP_RETRY_DELAY_S:-15}"
case "$SWEEP_RETRY_DELAY_S" in ''|*[!0-9]*) SWEEP_RETRY_DELAY_S=15 ;; esac
SWEEP_RETRY_DELAY_S="${SWEEP_RETRY_DELAY_S#"${SWEEP_RETRY_DELAY_S%%[!0]*}"}"
SWEEP_RETRY_DELAY_S="${SWEEP_RETRY_DELAY_S:-0}"
if [ "${#SWEEP_RETRY_DELAY_S}" -gt 4 ] \
   || [ "$SWEEP_RETRY_DELAY_S" -gt 3600 ]; then
  SWEEP_RETRY_DELAY_S=15
fi
SWEEP_RETRY_MIN_DEFAULT=$(( SWEEP_BUDGET_S / 5 ))
SWEEP_RETRY_MIN_REMAINING_S="${SWEEP_RETRY_MIN_REMAINING_S:-$SWEEP_RETRY_MIN_DEFAULT}"
case "$SWEEP_RETRY_MIN_REMAINING_S" in ''|*[!0-9]*) SWEEP_RETRY_MIN_REMAINING_S="$SWEEP_RETRY_MIN_DEFAULT" ;; esac
SWEEP_RETRY_MIN_REMAINING_S="${SWEEP_RETRY_MIN_REMAINING_S#"${SWEEP_RETRY_MIN_REMAINING_S%%[!0]*}"}"
SWEEP_RETRY_MIN_REMAINING_S="${SWEEP_RETRY_MIN_REMAINING_S:-$SWEEP_RETRY_MIN_DEFAULT}"
if [ "${#SWEEP_RETRY_MIN_REMAINING_S}" -gt 4 ] \
   || [ "$SWEEP_RETRY_MIN_REMAINING_S" -gt "$SWEEP_BUDGET_S" ]; then
  SWEEP_RETRY_MIN_REMAINING_S="$SWEEP_RETRY_MIN_DEFAULT"
fi
sweep_no_report_rank() { # <curl_rc> <body> <reported yes|no> -> severity rank
  local rc="$1" body="$2" reported="$3"
  if [ "$rc" -eq 28 ]; then printf '0'
  elif [ "$rc" -ne 0 ]; then printf '3'
  elif [ "$reported" = "yes" ]; then printf '%s' '-1'
  elif [ -z "${body//[[:space:]]/}" ]; then printf '1'
  else printf '2'
  fi
}
SWEEP_PRIOR_BAD_SET=0
SWEEP_PRIOR_BAD_RANK=-1
SWEEP_PRIOR_BAD_RUN=""
SWEEP_PRIOR_BAD_RC=0
SWEEP_ATTEMPTS=0
while :; do
  SWEEP_ATTEMPTS=$(( SWEEP_ATTEMPTS + 1 ))
  SWEEP_REMAINING=$(( SWEEP_DEADLINE - $(date +%s) ))
  if [ "$SWEEP_REMAINING" -le 0 ]; then break; fi
  SWEEP_TIMEOUT_S="$SWEEP_REMAINING"
  RUN=""
  CURL_RC=0
  ATTEMPT_START="$(date +%s)"
  RUN="$(curl -sS -m "$SWEEP_TIMEOUT_S" -X POST -H "Authorization: Bearer $KEY" \
    -H "Content-Type: application/json" -d '{}' \
    "${API}/v1/internal/backups/sweep" 2>/dev/null)" || CURL_RC=$?
  ATTEMPT_ELAPSED=$(( $(date +%s) - ATTEMPT_START ))
  ATTEMPT_REPORTED="$(printf '%s' "$RUN" | jq -r 'if (type=="object") and (.status|type=="string") and (.status|test("\\S")) then "yes" else "no" end' 2>/dev/null || echo no)"
  case "$ATTEMPT_REPORTED" in yes) ;; *) ATTEMPT_REPORTED=no ;; esac
  # rc=28 (our own ceiling) and any READABLE app report are terminal — a
  # report means the sweep already ran, so a transport rc that still delivered
  # one must not trigger a second full-budget sweep.
  RETRYABLE=1
  if [ "$CURL_RC" -eq 28 ] || [ "$ATTEMPT_REPORTED" = "yes" ]; then
    RETRYABLE=0
  fi
  ATTEMPT_RANK="$(sweep_no_report_rank "$CURL_RC" "$RUN" "$ATTEMPT_REPORTED")"
  if [ "$ATTEMPT_RANK" -ge 0 ] \
     && { [ "$SWEEP_PRIOR_BAD_SET" = "0" ] || [ "$ATTEMPT_RANK" -gt "$SWEEP_PRIOR_BAD_RANK" ]; }; then
    SWEEP_PRIOR_BAD_SET=1
    SWEEP_PRIOR_BAD_RANK="$ATTEMPT_RANK"
    SWEEP_PRIOR_BAD_RUN="$RUN"
    SWEEP_PRIOR_BAD_RC="$CURL_RC"
  fi
  if [ "$RETRYABLE" = "1" ] && [ "$SWEEP_ATTEMPTS" -lt "$SWEEP_MAX_ATTEMPTS" ]; then
    REMAINING_AFTER=$(( SWEEP_DEADLINE - $(date +%s) ))
    if [ "$REMAINING_AFTER" -gt 1 ] && [ "$REMAINING_AFTER" -ge "$SWEEP_RETRY_MIN_REMAINING_S" ]; then
      RETRY_DELAY="$SWEEP_RETRY_DELAY_S"
      if [ "$RETRY_DELAY" -ge "$REMAINING_AFTER" ]; then
        RETRY_DELAY=$(( REMAINING_AFTER - 1 ))
      fi
      log "sweep attempt ${SWEEP_ATTEMPTS}/${SWEEP_MAX_ATTEMPTS} returned no readable report (curl rc=${CURL_RC}, took ${ATTEMPT_ELAPSED}s) — retrying in ${RETRY_DELAY}s with ${REMAINING_AFTER}s of the sweep budget left"
      if [ "$RETRY_DELAY" -gt 0 ]; then sleep "$RETRY_DELAY"; fi
      continue
    fi
  fi
  break
done
FINAL_RANK="$(sweep_no_report_rank "$CURL_RC" "$RUN" "$ATTEMPT_REPORTED")"
if [ "$FINAL_RANK" -ge 0 ] && [ "$SWEEP_PRIOR_BAD_SET" = "1" ] \
   && [ "$SWEEP_PRIOR_BAD_RANK" -gt "$FINAL_RANK" ]; then
  log "sweep retries exhausted without a readable report — preserving the earlier no-readable-report failure (curl rc=${SWEEP_PRIOR_BAD_RC}) for classification"
  RUN="$SWEEP_PRIOR_BAD_RUN"
  CURL_RC="$SWEEP_PRIOR_BAD_RC"
fi
SWEEP_ELAPSED=$(( $(date +%s) - SWEEP_START ))
# #10234 review P1: name the SHAPE, and do not fold two different faults into
# one. rc=28 is the caller's OWN ceiling (a budget artifact). ANY other non-zero
# rc (with or without a partial body) is a TRANSPORT fault — measured in production as rc=56 at 201s
# and 480s of a 600s budget, i.e. the driver still had 399s/120s of patience
# left, so calling that a "budget timeout" would assert a cause it never
# observed. rc=0 with an empty body is a completed exchange that carried no
# report. Only the two budget/empty shapes are judged against completion age;
# a transport fault stays loud.
# #12264: keep the body EXACTLY as the call returned it. The rewrite below
# substitutes the driver's OWN bodies for three shapes, and "did the app send me a
# status?" must be answered about what came back over the wire — not about the
# driver's own stand-in. `RUN_SUBSTITUTED` (read ONLY by the first log line below)
# records that substitution so that line can keep naming the SHAPE: a budget timeout
# arrived with no body at all, and "the body carried no readable status" would
# describe a body that never came (#12264 round 6). `RUN_REPORTED` is the other flag:
# it drives `SWEEP_REPORT_READ`, the catch-all incident and the terminal `*)` arm,
# none of which those three substituted statuses can reach (they have their own arms).
RAW_RUN="$RUN"
RUN_SUBSTITUTED=0
if [ "$CURL_RC" -eq 28 ]; then
  RUN='{"status":"driver_timeout"}'; RUN_SUBSTITUTED=1
elif [ "$CURL_RC" -ne 0 ]; then
  RUN='{"status":"transport_error"}'; RUN_SUBSTITUTED=1
elif [ -z "${RUN//[[:space:]]/}" ]; then
  # #12264 finding 3: `-z` alone only catches a zero-length body. `$( )` strips
  # trailing NEWLINES but not a `\r` or spaces, so a 200 carrying "\r\n" arrived
  # non-empty, jq then read pure whitespace as NO input (exit 0, prints nothing),
  # the `|| echo` fallback never fired, and the run published a BLANK status while
  # filing a categorical outage. Treat whitespace-only as the empty exchange it is.
  RUN='{"status":"empty_response"}'; RUN_SUBSTITUTED=1
fi
# Trim surrounding whitespace: a reported `" backed_up"` is still a SUCCESS report,
# and an untrimmed one reached the catch-all and filed "backups are NOT running".
RUN_STATUS="$(printf '%s' "$RUN" | jq -r 'if type=="object" then ((.status // "error") | tostring | gsub("^\\s+|\\s+$"; "")) else "error" end' 2>/dev/null || echo error)"
# #12264: `error` above is DERIVED, never reported — that expression synthesizes it
# for a body that carries no usable status. Three shapes land on it and they must
# not share a claim: a body that is NOT a JSON object (a proxy's HTML 502, a
# truncated payload), a JSON object whose `.status` is absent/null/false (jq's `//`
# replaces exactly the falsy values, so `{}`, `{"status":null}` and `{"status":false}`
# all derive `error`), and the app's own `{"status":"error"}`. Two MORE shapes do
# not derive `error` but are equally unreadable, and this flag catches them: a blank
# string (`{"status":""}`, `{"status":"   "}` survives `//`) and a non-string
# truthy value (`{"status":123}`, `{"status":0}` survives `//` and `tostring` makes
# it `123`/`0`). Of all of them, only `{"status":"error"}` is a report the app made. This flag answers exactly that
# question, so neither a summary nor a filed incident has to credit the app with a
# status it never sent. `test("\\S")` makes it agree with the body guard above: an
# all-whitespace status is not a status. The `|| echo no` and the case below degrade
# fail-closed on every degradation path: an unparseable body makes jq exit 5, so
# `|| echo no` answers `no`; an empty/whitespace body makes jq exit 0 and print
# nothing, so the flag is empty and the `case` below normalises it to `no`. Neither
# path can leave the flag reading `yes`.
RUN_REPORTED="$(printf '%s' "$RAW_RUN" | jq -r 'if (type=="object") and (.status|type=="string") and (.status|test("\\S")) then "yes" else "no" end' 2>/dev/null || echo no)"
case "$RUN_REPORTED" in yes) ;; *) RUN_REPORTED=no ;; esac
# #12135 review round 4 (F1a): the driver's OWN classification of "no sweep report
# was read" — the same four statuses the ride-along skip list carries (the
# purge/reconcile guard's own `RUN_STATUS` test, "the skip set is FOUR
# statuses") and the no-report terminal arm on the driver side already names. The
# CLI terminal summary must key on THIS, not on a per-status guess inside one branch:
# `transport_error` sets `NO_COVERAGE=1` unconditionally in its own case arm, so any
# "no report" arm placed in the NO_COVERAGE=0 branch is unreachable for it — an arm
# that reads like coverage and can never run. One flag, both branches, all four
# statuses — plus any body that carries no readable status, which is the fifth way
# to read no report (#12264).
SWEEP_REPORT_READ=1
case "$RUN_STATUS" in
  already_running|driver_timeout|transport_error|empty_response) SWEEP_REPORT_READ=0 ;;
esac
# #12264: the flag must key on "the app sent a status I could read", not on the
# derived string and not on the body's TYPE alone (an object can carry no status).
[ "$RUN_REPORTED" = "yes" ] || SWEEP_REPORT_READ=0
# Security review: RUN_STATUS is app-controlled — never publish it verbatim. A body
# that carried a blank status must not publish `status=` (an empty field reads as a
# driver bug, and `status=<unreadable>` is what this run actually measured).
RUN_STATUS_SAFE="$(redact "$RUN_STATUS")"
[ -n "$RUN_STATUS_SAFE" ] || RUN_STATUS_SAFE="<unreadable>"
# Review P2 (bug-deep): `teams_backed_up` counts only DEFAULT-graph backups, so
# a team whose default is legitimately empty while a CUSTOM graph archived
# reads as 0. `graph_totals.backed_up` is the real coverage signal.
GRAPHS_BACKED_UP="$(printf '%s' "$RUN" | jq -r '.graph_totals.backed_up // 0' 2>/dev/null || echo 0)"
[ -n "$GRAPHS_BACKED_UP" ] || GRAPHS_BACKED_UP=0
GRAPHS_ATTEMPTED="$(printf '%s' "$RUN" | jq -r '.graph_totals.attempted // 0' 2>/dev/null || echo 0)"
[ -n "$GRAPHS_ATTEMPTED" ] || GRAPHS_ATTEMPTED=0
# ── 4a-bis. WHAT the sweep did with each graph, not just how many it wrote ──
# #9361: the response already carries `results` — one entry per enumerated
# team, each with the per-graph status the sweep reached (`backed_up`,
# `empty_skipped`, `data_loss_candidate`, `aborted_size_guard`, `error`, …).
# The driver published only `graph_totals.backed_up`, so an incident could
# assert "backups are NOT running" without ever reading the reason, and three
# very different runs produced that one sentence: an all-graphs-empty steady
# state, one guarded graph, and a genuine total outage. The distribution is
# the datum that tells them apart, and it was in hand the whole time.
#
# The fallback is PER RESULT, never per run: a result that carries a `graphs`
# map contributes its GRAPH statuses, a result that carries none (a busy team
# lock `{"status":"error",…}`, a per-org exception, a graph-list resolution
# failure `{"status":"error","resolution":true}`) contributes its OWN status.
# Deciding that globally — "if ANY result had a graphs map, publish only graph
# statuses" — silently dropped every failing team from the distribution
# (review P1): a mixed run then published `empty_skipped=78` and the body's
# "the pool is residue" gloss while one org had failed outright, which is the
# #9361 defect (a reason that was not the measured one) one level up.
# NOTE the denominator: the counts mix graph-level and org-level results, so
# they are only equal to `graph_totals.attempted` when every result resolved a
# graph map — the log/body name both figures rather than implying they match.
# Security review: SWEEP_REASONS derives from app-controlled `status` strings —
# scrub it like every other app-derived value published here (RUN_STATUS_SAFE,
# STORAGE_ERR_SAFE, LAST_SWEEP_SAFE), even though today's statuses are literals.
# Redaction runs per STATUS, before the counts are appended: `redact`'s
# long-token rule (20+ chars of [A-Za-z0-9+/_.=-]) would otherwise swallow a
# legitimate pair like `data_loss_candidate=1` (21 chars) as a secret shape.
SWEEP_REASONS="$(
  printf '%s' "$RUN" | jq -r '
    [ (.results // {}) | to_entries[] | (.value // {}) as $res
      | ( ($res.graphs // {}) | to_entries[]
          | (if (.value | type) == "object" then (.value.status // "unknown") else "unknown" end) ),
        ( select(((($res.graphs // {}) | length) == 0)) | ($res.status // "unknown") )
    ] | .[]' 2>/dev/null \
    | while IFS= read -r sweep_status; do redact "$sweep_status"; echo; done \
    | sort | uniq -c | awk '{c=$1; $1=""; sub(/^ /, ""); printf "%s%s=%s", (NR>1?" ":""), $0, c}' \
    || true
)"
if [ "$RUN_REPORTED" = "yes" ] || [ "$RUN_SUBSTITUTED" = "1" ]; then
  log "sweep status: $RUN_STATUS_SAFE (took ${SWEEP_ELAPSED}s, curl rc=${CURL_RC})"
else
  # #12264: printing the derived token bare would credit the app with a status it
  # never sent — and this is the first line an operator greps after a red run. No
  # parenthetical quoting it either: for `{"status":123}` the token came OFF THE
  # WIRE (stringified by `tostring`), not from the driver, so "driver-derived '<x>'"
  # was untrue for exactly the shapes this branch exists for. Nothing is republished
  # here: the incident carries the RAW body (truncated + redacted), which is where an
  # operator reads what actually arrived.
  log "sweep status: <unreadable> — the body carried no readable status (took ${SWEEP_ELAPSED}s, curl rc=${CURL_RC})"
fi
if [ -n "$SWEEP_REASONS" ]; then
  log "sweep per-graph outcomes: ${SWEEP_REASONS} (graph_totals: attempted ${GRAPHS_ATTEMPTED}, backed up ${GRAPHS_BACKED_UP})"
fi

# ── 4b. enabled-but-backing-up-nothing (#2823 shape, #2796) ─────────────────
# A sweep that backed up ZERO teams while the R2 pool already holds team
# prefixes is NOT a healthy run — it is the #2823 empty-enumeration class
# (`no_teams`/`no_eligible_teams`/`no_work`, which mean the sweep enumerated
# and found nothing to write). An UNMEASURABLE pool is loud too (unknown ≠
# empty). The chronic 0-team pre-beta state (pool MEASURED empty) stays
# silent: the false-positive envelope requires BOTH surfaces to be empty.
NO_COVERAGE=0
case "$RUN_STATUS" in
  backed_up|degraded)
    ;;
  already_running)
    # The app reports a held lock as a 200 body status=already_running (not an
    # HTTP 202). A lock that is NEVER released looks exactly like a healthy
    # running sweep from this leg, so gate on the sweep's own freshness: a
    # usable last_sweep_at older than the driver-down window means stuck, and
    # an UNVERIFIABLE lock with data in the pool is not healthy either
    # (review R5/R2a/Test).
    last_ts=0
    if [ -n "$LAST_SWEEP_AT" ]; then
      last_ts="$(date -d "$LAST_SWEEP_AT" +%s 2>/dev/null || echo 0)"
    fi
    if [ "$last_ts" != "0" ]; then
      # #10234 review P2 (round 20): the SAME field and the SAME hazard the
      # driver_timeout/empty_response arm handles below — a stamp in the FUTURE
      # makes the age negative, and a negative age is never `> DRIVER_DOWN_MIN`,
      # so a skewed or corrupt ops/state.json read as `healthy` from THIS arm
      # forever (exit 0, nothing filed, and an age printed that cannot be true).
      # The two arms must not disagree about the same field, so corruption is
      # classified here too, and it reds regardless of the pool — exactly as
      # below. The tolerated side of the same 300s grace clamps the age rather
      # than publishing a negative one.
      LOCK_NOW_S="$(date +%s)"
      if [ "$last_ts" -gt $(( LOCK_NOW_S + 300 )) ]; then
        log "sweep lock held and last_sweep_at is dated in the FUTURE (${last_ts} > now) — corrupt or skewed state, filing SWEEP_NO_COVERAGE (job red)"
        file_alert SWEEP_NO_COVERAGE "[DR] SWEEP_NO_COVERAGE — last_sweep_at is in the future" \
          "the app reported already_running (lock held) and /status reports last_sweep.last_sweep_at dated in the FUTURE, which no clock-consistent writer can produce. A completion stamp in the future makes the age negative, so the held lock would otherwise read as healthy forever — this is corruption or clock skew in ops/state.json, not a healthy held lock. Last known last_sweep=${LAST_SWEEP_SAFE}." ""
        NO_COVERAGE=1
      else
        last_age_min=$(( (LOCK_NOW_S - last_ts) / 60 ))
        LOCK_SKEW_NOTE=""
        if [ "$last_age_min" -lt 0 ]; then
          LOCK_SKEW_NOTE=" (that stamp is $(( last_ts - LOCK_NOW_S ))s AHEAD of this runner — inside the 300s skew grace, so the age is reported as 0m)"
          last_age_min=0
        fi
        if [ "$last_age_min" -gt "$DRIVER_DOWN_MIN" ]; then
          log "sweep lock held but the last real sweep was ${last_age_min}m ago (> ${DRIVER_DOWN_MIN}m) — filing SWEEP_NO_COVERAGE (job red)"
          file_alert SWEEP_NO_COVERAGE "[DR] SWEEP_NO_COVERAGE — sweep lock stuck" \
            "the app reported already_running (lock held) and last_sweep.last_sweep_at is ${last_age_min}m old (> ${DRIVER_DOWN_MIN}m). The lock appears stuck; backups are NOT running. Check the app's sweep lock." ""
          NO_COVERAGE=1
        else
          log "sweep lock held; last real sweep ${last_age_min}m ago${LOCK_SKEW_NOTE} — healthy"
        fi
      fi
    elif [ "$R2_LIST_OK" != "1" ] || [ "${R2_TEAM_COUNT:-0}" -gt 0 ]; then
      # An UNMEASURED pool is never "empty" (review P1, three reviewers):
      # requiring a MEASURED pool here let a stuck lock + failed listing exit 0
      # silently — the exact #2790 class this PR exists to close.
      log "sweep lock held, no usable last_sweep_at, and the pool is not measured-empty (R2_LIST_OK=${R2_LIST_OK}, ${R2_TEAM_COUNT} prefix(es)) — filing SWEEP_NO_COVERAGE (job red)"
      file_alert SWEEP_NO_COVERAGE "[DR] SWEEP_NO_COVERAGE — sweep lock unverifiable" \
        "the app reported already_running (lock held) but /status carries no usable last_sweep.last_sweep_at (the sweep never completed, or ops/state.json is missing), and the R2 pool is NOT measured-empty (R2_LIST_OK=${R2_LIST_OK}, ${R2_TEAM_COUNT} team prefix(es)). The lock state cannot be verified — backups may not be running. Check the app's sweep lock and the R2 access key's ListObjects permission." ""
      NO_COVERAGE=1
    else
      log "sweep lock held; no usable last_sweep_at and the pool is measured empty — leaving silent"
    fi
    ;;
  no_teams|no_eligible_teams|no_work)
    # Review P2 (bug-deep): a team whose DEFAULT graph is legitimately empty
    # while a CUSTOM graph archived reads as 0 teams but real coverage exists.
    if [ "${GRAPHS_BACKED_UP:-0}" -gt 0 ]; then
      log "sweep status=$RUN_STATUS_SAFE but ${GRAPHS_BACKED_UP} graph(s) were backed up — coverage is not zero"
      # Review R1 (P2): coverage EXISTS on this run, so an open
      # SWEEP_NO_COVERAGE must close here — otherwise a recovered pipeline
      # keeps a stale incident open forever and its dedup object absorbs the
      # next genuine occurrence (alert rot). The enabled+stale/empty arms all
      # set NO_COVERAGE=1 and file; this arm is the one covered path.
      resolve_global SWEEP_NO_COVERAGE \
        "Resolved — ${GRAPHS_BACKED_UP} graph(s) backed up (status=$RUN_STATUS_SAFE; default graphs empty, custom graphs covered)."
    elif [ "$R2_LIST_OK" != "1" ]; then
      # Unknown ≠ empty (review R5): the pool could hold teams we cannot see.
      log "sweep backed up 0 teams (status=$RUN_STATUS_SAFE) and the R2 pool could NOT be measured — filing SWEEP_NO_COVERAGE (job red)"
      file_alert SWEEP_NO_COVERAGE "[DR] SWEEP_NO_COVERAGE — enabled, 0 teams, pool unmeasurable" \
        "sweep status=${RUN_STATUS_SAFE} and the R2 pool listing failed (unknown is not empty), so coverage cannot be confirmed. The sweep is enabled but may be backing up nothing (#2823). Check the R2 access key's ListObjects permission and re-run." ""
      NO_COVERAGE=1
    elif [ "${R2_TEAM_COUNT:-0}" -gt 0 ]; then
      log "sweep backed up 0 teams but the R2 pool holds ${R2_TEAM_COUNT} team prefix(es) — filing SWEEP_NO_COVERAGE (job red)"
      # #9361: name WHAT the run did with each graph. Without it this body
      # asserts an outage it has not measured; with it, `empty_skipped=79`
      # (nothing existed to write) reads differently from `error=79` (the
      # writes failed), which is the whole difference between "the pool is
      # residue from when these teams had data" and "backups stopped".
      file_alert SWEEP_NO_COVERAGE "[DR] SWEEP_NO_COVERAGE — enabled but 0 teams backed up" \
        "sweep status=${RUN_STATUS_SAFE} but the R2 pool holds ${R2_TEAM_COUNT} team prefix(es); last_sweep=${LAST_SWEEP_SAFE}. The sweep is enabled yet backed up 0 teams (#2823). Per-graph outcomes on this run: ${SWEEP_REASONS:-unreported} (graph_totals attempted ${GRAPHS_ATTEMPTED}; a team whose graphs could not be resolved is counted by its own status, so these do not always add up). Read those before concluding: all-empty_skipped means the enumerated graphs hold no data to write (the pool is residue); error means the write was attempted and failed (the sweep or the storage is broken); data_loss_candidate / aborted_size_guard / p0_guard_failed mean a data-protection guard fired and blocked the write (look at the graph, not the storage)." ""
      NO_COVERAGE=1
    else
      log "sweep found 0 teams and the R2 pool is empty — chronic pre-beta state, no incident"
    fi
    ;;
  driver_timeout|empty_response)
    # #4939: the driver's own patience ran out. The sweep is NOT proven stopped —
    # the exempt route has no server-side ceiling and an abandoned request keeps
    # running — so this must not claim "backups are NOT running", and the purge/
    # reconcile ride-along is skipped below (see the ride-along guard) while the
    # sweep may still hold the per-org locks.
    #
    # #10234: a BUDGET timeout is not, by itself, a COVERAGE outage. This arm
    # used to red the run and file `SWEEP_NO_COVERAGE` on ANY timeout, while its
    # own body admitted the sweep might still be running — so it asserted a
    # coverage failure it had not measured. On `main` that produced 127
    # recurrences against a pipeline that was landing a sweep every hour: the
    # false red sat on the trunk continuously from at least 08:26Z.
    #
    # What this leg CAN prove is narrower, and it is already in hand: how old
    # the last COMPLETED sweep is. `last_sweep_at` is written only when the
    # roll-up REACHES ITS END (tortoise/backup_sweep.py ~1837-1842), so its
    # presence/advance proves completion — but the VALUE it carries is the
    # roll-up's START (`now` is captured at function entry, ~:1666, and the
    # hosted caller passes no `now`), so `timeout_age_min` is an UPPER BOUND of
    # the completion age, overstated by the sweep's own duration (~19-34 min).
    # That direction is fail-closed (it can only red EARLIER, never green
    # later), which is why the same bound the held-lock arm and the direct-R2
    # leg use is still the right one. Fail-closed is kept:
    # an unusable `last_sweep_at` with a pool that is not measured-empty is red
    # (a timeout plus no completion evidence is exactly the #2790 class), and a
    # completed sweep older than the bound is red with an age attached.
    #
    # No resolve here on purpose: a timeout is not positive coverage evidence,
    # so an open SWEEP_NO_COVERAGE is closed by a run that actually reports
    # (`backed_up`/`degraded`), never by this one going quiet.
    TIMEOUT_LAST_TS=0
    if [ -n "$LAST_SWEEP_AT" ]; then
      TIMEOUT_LAST_TS="$(date -d "$LAST_SWEEP_AT" +%s 2>/dev/null || echo 0)"
    fi
    # #10234 review P2 (round 2): a stamp in the FUTURE makes the age negative,
    # and a negative age is never `> DRIVER_DOWN_MIN` — a skewed or corrupt
    # ops/state.json would then read as fresh forever. A future stamp is
    # CORRUPTION, though, not "no sweep yet", so it must NOT share the benign
    # measured-empty-pool envelope below: it reds regardless of the pool.
    # (Round 1 routed both into the same else and a corrupt state file went
    # silent whenever the pool happened to be measured empty.)
    NOW_S="$(date +%s)"
    TIMEOUT_STAMP="missing"
    if [ "$TIMEOUT_LAST_TS" != "0" ]; then
      if [ "$TIMEOUT_LAST_TS" -gt $(( NOW_S + 300 )) ]; then
        TIMEOUT_STAMP="future"
      else
        TIMEOUT_STAMP="usable"
      fi
    fi
    if [ "$TIMEOUT_STAMP" = "future" ]; then
      log "sweep ${RUN_STATUS_SAFE} and last_sweep_at is dated in the FUTURE (${TIMEOUT_LAST_TS} > now) — corrupt or skewed state, filing SWEEP_NO_COVERAGE (job red)"
      file_alert SWEEP_NO_COVERAGE "[DR] SWEEP_NO_COVERAGE — last_sweep_at is in the future" \
        "the driver got no report from POST /v1/internal/backups/sweep after ${SWEEP_ELAPSED}s (curl exit ${CURL_RC}, status=${RUN_STATUS_SAFE}) and /status reports last_sweep.last_sweep_at dated in the FUTURE, which no clock-consistent writer can produce. A completion stamp in the future makes the age negative, so it would otherwise read as fresh forever — this is corruption or clock skew in ops/state.json, not a benign empty deployment. Last known last_sweep=${LAST_SWEEP_SAFE}." ""
      NO_COVERAGE=1
    elif [ "$TIMEOUT_STAMP" = "usable" ]; then
      timeout_age_min=$(( (NOW_S - TIMEOUT_LAST_TS) / 60 ))
      # #10234 review P2 (round 17): a stamp inside the skew grace but AHEAD of
      # this runner yields a negative age, so the only record a green run leaves
      # reported "was -2m ago" — an impossible age. Clamp it and say why, rather
      # than publishing arithmetic that cannot be true.
      SWEEP_SKEW_NOTE=""
      if [ "$timeout_age_min" -lt 0 ]; then
        SWEEP_SKEW_NOTE=" (that stamp is $(( TIMEOUT_LAST_TS - NOW_S ))s AHEAD of this runner — inside the 300s skew grace, so the age is reported as 0m)"
        timeout_age_min=0
      fi
      if [ "$timeout_age_min" -gt "$DRIVER_DOWN_MIN" ]; then
        log "sweep ${RUN_STATUS_SAFE} and the last COMPLETED sweep was ${timeout_age_min}m ago (> ${DRIVER_DOWN_MIN}m) — filing SWEEP_NO_COVERAGE (job red)"
        file_alert SWEEP_NO_COVERAGE "[DR] SWEEP_NO_COVERAGE — no sweep has completed within the driver-down window" \
          "the driver got no report from POST /v1/internal/backups/sweep after ${SWEEP_ELAPSED}s (curl exit ${CURL_RC}, status=${RUN_STATUS_SAFE}), and the last COMPLETED sweep is ${timeout_age_min}m old (> ${DRIVER_DOWN_MIN}m). Unlike a bare budget timeout this IS coverage evidence: no sweep has landed inside the declared driver-down window, so sweeps have stopped completing. Last known last_sweep=${LAST_SWEEP_SAFE}." ""
        NO_COVERAGE=1
      else
        # #10234 review P1 (round 3) / P2 (round 4): a fresh completion stamp
        # proves the ROLL-UP finished — `last_sweep_at` is written unconditionally
        # before the outcome is computed (backup_sweep.py:1842 precedes the status
        # assignment) — so it does not prove the POOL is servable. Of the three
        # direct-R2 stale causes, exactly ONE has no healthy reading: an archive
        # timestamp that cannot be parsed (the `newest_ts = 0` branch, which sets
        # `POOL_UNPARSEABLE`), i.e. the pool's AGE is
        # unmeasurable. That one reds. The other two are deliberately NOT gated
        # here: "team prefix present but no default archive" (that branch's own log
        # line) is precisely what a team whose DEFAULT graph is legitimately empty
        # looks like while a
        # CUSTOM graph archives — this leg is DEFAULT-only by design (#2375), and
        # the `no_teams|no_work` arm above RESOLVES SWEEP_NO_COVERAGE on that
        # shape. Reding it (which round 3 did) would red every timeout run forever
        # for a healthy custom-only team, so 78h pins it GREEN.
        # The incident for the unparseable cause is filed by the pooled POOL_STALE
        # site, which already set LOUD; this arm only explains the verdict.
        if [ "${POOL_UNPARSEABLE:-0}" = "1" ]; then
          # The incident itself was filed by the pooled POOL_STALE site above
          # (which already set LOUD), so this run is RED regardless; this line
          # says WHY the fresh stamp did not make it green. Filing from here as
          # well would give one condition two file sites.
          log "sweep ${RUN_STATUS_SAFE} with a fresh completion stamp, BUT the direct-R2 leg could not read an archive timestamp (pool age UNMEASURABLE) — a fresh stamp proves the ROLL-UP finished, not that the pool is servable; POOL_STALE is the filing."
        else
          # #10234 review P2 (round 2): the ride-alongs are SKIPPED on this shape
          # (a timeout may still hold the server-side per-org locks), and the run
          # is green — so say it here rather than leaving it to the adjacent
          # "sweep skipped" line. An absent PURGE_FAILED on this run is not
          # evidence that erasure ran.
          # #10234 review P2 (round 7): name the CAUSE for the shape, not one
          # cause for both. `driver_timeout` means the caller's own ceiling was
          # hit; `empty_response` means curl COMPLETED (rc=0) and the exchange
          # carried no body — a server/proxy fault, never a budget artifact. On a
          # green run this line is the ONLY record, so a wrong cause here IS the
          # whole evidence.
          if [ "$RUN_STATUS" = "empty_response" ]; then
            SWEEP_CAUSE="the exchange COMPLETED (curl rc=0) but carried no report body — a server/proxy fault, not a budget artifact"
          else
            SWEEP_CAUSE="the driver's own ceiling was hit (rc=${CURL_RC}), so the CLIENT stopped waiting (this says nothing about whether the pipeline stopped)"
          fi
          log "sweep ${RUN_STATUS_SAFE} (curl rc=${CURL_RC}, took ${SWEEP_ELAPSED}s) — the last COMPLETED sweep was ${timeout_age_min}m ago (<= ${DRIVER_DOWN_MIN}m)${SWEEP_SKEW_NOTE}: ${SWEEP_CAUSE}; leaving SWEEP_NO_COVERAGE unchanged. NOTE: the purge/reconcile ride-alongs are SKIPPED for this run (the sweep may still hold the server-side locks), so this run is NOT evidence that erasure or revocation ran."
        fi
      fi
    elif [ "$R2_LIST_OK" != "1" ] || [ "${R2_TEAM_COUNT:-0}" -gt 0 ]; then
      # No completion evidence at all (absent or unparseable) and a pool that is
      # NOT measured-empty: unknown is not healthy (#2790).
      log "sweep ${RUN_STATUS_SAFE}, no usable last_sweep_at, and the pool is NOT measured-empty (R2_LIST_OK=${R2_LIST_OK}, ${R2_TEAM_COUNT} prefix(es)) — filing SWEEP_NO_COVERAGE (job red)"
      # #10234 review P2 (round 8): the TITLE must not name a budget timeout for
      # `empty_response`, where curl exited 0 and the exchange completed. A title
      # that contradicts its own body is the #5114 class this change closes.
      if [ "$RUN_STATUS" = "empty_response" ]; then
        NOCOV_TITLE="[DR] SWEEP_NO_COVERAGE — the sweep call returned no report body and completion cannot be verified"
      else
        NOCOV_TITLE="[DR] SWEEP_NO_COVERAGE — sweep timed out and completion cannot be verified"
      fi
      file_alert SWEEP_NO_COVERAGE "$NOCOV_TITLE" \
        "the driver got no report from POST /v1/internal/backups/sweep after ${SWEEP_ELAPSED}s (curl exit ${CURL_RC}, status=${RUN_STATUS_SAFE}) and /status carries no usable last_sweep.last_sweep_at (absent or unparseable), so there is no evidence any sweep has completed. The R2 pool is NOT measured-empty (R2_LIST_OK=${R2_LIST_OK}, ${R2_TEAM_COUNT} team prefix(es)), so this cannot be read as the chronic pre-beta empty state. Check the app's sweep lock and its ops/state.json." ""
      NO_COVERAGE=1
    else
      # Absent stamp + measured-empty pool: the documented chronic pre-beta
      # envelope, NOT a fault (see the 0-team false-positive envelope).
      log "sweep ${RUN_STATUS_SAFE}, no usable last_sweep_at, and the pool is measured empty — leaving silent (chronic pre-beta envelope)"
    fi
    ;;
  transport_error)
    # #10234 review P1: the connection died mid-response, or curl refused its own
    # arguments. This is NOT a budget artifact — measured in production as rc=56
    # at 201s and 480s of a 600s budget, i.e. the driver still had patience left
    # — so it must not borrow the timeout arm's softening, and it must not be
    # reported as "the sweep backed up nothing" either (that is the catch-all's
    # claim and this run never received a report to make it from).
    log "sweep transport_error (curl rc=${CURL_RC}, took ${SWEEP_ELAPSED}s) — filing SWEEP_NO_COVERAGE (job red)"
    file_alert SWEEP_NO_COVERAGE "[DR] SWEEP_NO_COVERAGE — the sweep call failed in transport" \
      "the driver's POST /v1/internal/backups/sweep failed after ${SWEEP_ELAPSED}s with curl exit ${CURL_RC} and no usable body. That is not a budget expiry (rc 28): the request itself broke — connection reset, TLS, or a curl argument error — so no outcome was read. Backups may or may not be running; check the app's /status last_sweep and the app logs. Last known last_sweep=${LAST_SWEEP_SAFE}." ""
    NO_COVERAGE=1
    ;;
  *)
    # Any other body status (error / enum_failed / unrecognized) means the
    # sweep tried and failed — loud REGARDLESS of pool state (the 0-team
    # envelope applies only to the enumerated-empty statuses above). That claim is
    # TRUE ONLY when the body actually reported a status: the derived-`error`
    # shapes fall to the else branch below, which says the outcome is UNMEASURED.
    if [ "$RUN_REPORTED" = "yes" ]; then
      log "sweep did not back up (status=$RUN_STATUS_SAFE) — filing SWEEP_NO_COVERAGE (job red)"
      file_alert SWEEP_NO_COVERAGE "[DR] SWEEP_NO_COVERAGE — enabled but the sweep backed up nothing" \
        "sweep status=${RUN_STATUS_SAFE} (raw: $(redact_truncate "$RUN" 300)). The sweep is enabled but backed up no team — backups are NOT running." ""
    else
      # #12264: the body carried no status this run could read (an HTML 502, a
      # truncated payload, or `{}` — `error` above is derived, not reported), so
      # "backed up no team / backups are NOT running" is a claim this run never
      # measured. The filing is still right and still fail-closed — NO report IS
      # no coverage evidence — but say what was measured, not what it implies.
      log "sweep returned no readable report — filing SWEEP_NO_COVERAGE (job red)"
      file_alert SWEEP_NO_COVERAGE "[DR] SWEEP_NO_COVERAGE — the sweep call returned no readable report" \
        "the driver's POST /v1/internal/backups/sweep answered, but the body carried no status this run could read (raw: $(redact_truncate "$RUN" 300)). No STATUS was read, so the sweep's own outcome is UNMEASURED: this incident is filed because no status was read, not because a zero was measured. Backups may or may not be running — check the app's /status last_sweep and the app logs." ""
    fi
    NO_COVERAGE=1
    ;;
esac

# ── 4. trash purge ride-along (#2304, wired #2317) + reconcile ride-along (#654) ──
# Both are skipped when the sweep's own locks may still be unresolved:
# already_running (the lock-holder is running; purge/reconcile would only queue
# behind it) or driver_timeout/empty_response (the pass may still hold the
# per-org locks server-side — see the #4939 note at the guard). Non-2xx is a hard failure for
# reconcile (the cron driver MUST NOT blind the pipeline — a silently skipped
# reconcile step is the same class of silent-no-op that left this endpoint
# uninvoked before #654). The purge erases EXPIRED trash tombstones (> 7-day
# grace) so the runbook's "erased within a day of expiry" claim stays true;
# a purge body of status "errors" (per-tombstone failures) is loud too — the
# per-team lock/retry anchors keep it safe to re-run next hour. #4612: both legs
# now file a dedup'd incident (PURGE_FAILED / RECONCILE_FAILED) at detection and
# resolve it on their OWN success evidence; we still track the run-scoped flags
# and exit AFTER heartbeat + self-heal so the driver still files health signals.
PURGE_FAILED=0
RECONCILE_FAILED=0
# #4939: a timed-out sweep may still hold the per-org locks server-side, so the
# ride-along is skipped for it exactly as for a held lock (already_running). Since
# #10234 the skip set is FOUR statuses: already_running, driver_timeout,
# empty_response and transport_error.
# #10234 review P1: `transport_error` (the connection died mid-response) is the
# same situation for this purpose — a reset connection says nothing about
# whether the server stopped the sweep, so the locks may still be held.
PURGE_LEG_OK=0
RECONCILE_LEG_OK=0
if [ "$RUN_STATUS" != "already_running" ] \
   && [ "$RUN_STATUS" != "driver_timeout" ] \
   && [ "$RUN_STATUS" != "transport_error" ] \
   && [ "$RUN_STATUS" != "empty_response" ]; then
  # #4612: each leg's OWN outcome is now filed as an incident, so a persistent
  # ride-along failure is no longer log-only. The shape comes from
  # ride_along_request (one place), because once these failures FILE a body
  # claiming `HTTP 000000` would publish a lie. Filing happens HERE (at
  # detection), not at the terminal exit arm: those arms are sequential, so
  # purge's `exit 1` would otherwise pre-empt a reconcile failure in the same
  # run. `file_alert` only sets LOUD — heartbeat + self-heal still run below.
  ride_along_request 300 -X POST \
    -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" -d '{}' \
    "${API}/v1/internal/backups/purge"
  PURGE_CODE="$RIDE_CODE"
  PURGE_RC="$RIDE_RC"
  PURGE_ELAPSED="$RIDE_ELAPSED"
  PURGE_SHAPE="$RIDE_SHAPE"
  PURGE_BODY="$RIDE_BODY"
  # A body we did not receive cannot carry a `.status`: name the SHAPE instead
  # of letting jq's empty-input behaviour read as a blank status.
  if [ "$PURGE_SHAPE" = "http" ]; then
    PURGE_ST="$(printf '%s' "$PURGE_BODY" | jq -r '.status // "error"' 2>/dev/null || echo error)"
  else
    PURGE_ST="$PURGE_SHAPE"
  fi
  [ -n "$PURGE_ST" ] || PURGE_ST="error"
  PURGE_ST_SAFE="$(redact "$PURGE_ST")"
  # Security review: the purge body is app-controlled and can carry a raw
  # exception string — redact it before it reaches the public log OR the public
  # issue body.
  PURGE_BODY_SAFE="$(redact_truncate "$PURGE_BODY" 300)"
  if [ "$PURGE_CODE" = "200" ] && { [ "$PURGE_ST" = "ok" ] || [ "$PURGE_ST" = "already_running" ]; }; then
    log "purge ride-along OK (status=$PURGE_ST_SAFE teams_purged=$(redact "$(printf '%s' "$PURGE_BODY" | jq -r '.teams_purged // 0' 2>/dev/null || echo 0)") took ${PURGE_ELAPSED}s)"
    # #3127/#4612: resolve ONLY on the strongest evidence — a purge that
    # ACTUALLY ran (status=ok). `already_running` means this leg queued behind a
    # held lock and proves NOTHING about erasure, so it neither files nor
    # resolves — and the reason is logged, so an incident left open by a stuck
    # lock is auditable rather than silent.
    if [ "$PURGE_ST" = "ok" ]; then
      PURGE_LEG_OK=1
      # The count is redact()ed here because the response body is app-controlled.
      resolve_global PURGE_FAILED "Resolved — the purge leg answered 200 status=ok (teams_purged=$(redact "$(printf '%s' "$PURGE_BODY" | jq -r '.teams_purged // 0' 2>/dev/null || echo 0)"))."
    else
      log "purge ride-along queued (status=already_running) — a held lock is not erasure evidence; leaving PURGE_FAILED unchanged"
    fi
  else
    log "purge ride-along FAILED (HTTP $PURGE_CODE curl_rc=$PURGE_RC shape=$PURGE_SHAPE status=$PURGE_ST_SAFE took ${PURGE_ELAPSED}s): $PURGE_BODY_SAFE"
    PURGE_ALERT_BODY="the hourly trash purge did not complete: HTTP ${PURGE_CODE}, curl exit ${PURGE_RC}, shape=${PURGE_SHAPE}, status=${PURGE_ST_SAFE}, after ${PURGE_ELAPSED}s on POST /v1/internal/backups/purge. Response: ${PURGE_BODY_SAFE}"
    case "$PURGE_SHAPE" in
      driver_timeout)
        PURGE_ALERT_BODY="$PURGE_ALERT_BODY The driver's own -m 300 ceiling was hit, so the purge may still be RUNNING server-side: this is not evidence it failed, only that it did not report in time, and expired trash is UNVERIFIED as erased for this run." ;;
      empty_response)
        # The exchange COMPLETED (rc 0) and a status code came back; only the body
        # is missing — so this is not "never reached a response".
        PURGE_ALERT_BODY="$PURGE_ALERT_BODY The endpoint answered HTTP ${PURGE_CODE} without a response body, so expired trash is UNVERIFIED as erased for this run." ;;
      transport_error)
        PURGE_ALERT_BODY="$PURGE_ALERT_BODY The request never reached a response (curl exit ${PURGE_RC}), so expired trash is UNVERIFIED as erased for this run." ;;
    esac
    if [ "$PURGE_ST" = "errors" ]; then
      PURGE_ALERT_BODY="$PURGE_ALERT_BODY The endpoint ran and reported per-org/per-graph failures, so expired rows for those orgs remain unerased — the per-org lock and the surviving tombstone row are the retry anchor, and the next hourly run retries them."
    fi
    # #4412/#4612: a 504 is answered WITH a body, so shape=http and the shape
    # `case` above cannot name it — and it is the shape the reporter observed.
    # A gateway timeout is an over-budget answer from a control plane that IS
    # answering (the reconcile leg's 2xx in the same run proves it), never a
    # general outage: the work may still complete server-side, so erasure is
    # UNVERIFIED, not disproven. The app's OWN wait-bound refusal (#4412) has
    # this shape; #4939 has since exempted `/v1/internal/` from that bound, so a
    # 504 here now most likely comes from the edge proxy — either way the
    # driver's reading is the same.
    if [ "$PURGE_CODE" = "504" ]; then
      PURGE_ALERT_BODY="$PURGE_ALERT_BODY HTTP 504 is a gateway timeout — an over-budget answer, not a general control-plane outage (the server's own wait-bound refusal has this shape, #4412); the purge may still be RUNNING server-side and erasure is UNVERIFIED for this run."
    fi
    file_alert PURGE_FAILED "[DR] PURGE_FAILED — the hourly trash purge did not complete" "$PURGE_ALERT_BODY" ""
    PURGE_FAILED=1
  fi
  ride_along_request 120 -X POST -H "Authorization: Bearer $KEY" \
    "${API}/v1/internal/reconcile"
  RECONCILE_CODE="$RIDE_CODE"
  RECONCILE_RC="$RIDE_RC"
  RECONCILE_ELAPSED="$RIDE_ELAPSED"
  RECONCILE_SHAPE="$RIDE_SHAPE"
  RECONCILE_BODY="$RIDE_BODY"
  # This route's only success signal is the 2xx — its body carries counters, no
  # `status` — so there is nothing stronger to resolve on. #4612 review: resolve
  # ONLY on a COMPLETED exchange. A `-m` timeout can still have received the 2xx
  # headers before stalling (curl writes its own `%{http_code}` and exits 28), so a
  # bare code test would read a transport failure as success and close a real
  # incident. rc 0 + a body (shape=http) + 2xx is the strongest evidence available.
  if [ "$RECONCILE_RC" = "0" ] && [ "$RECONCILE_SHAPE" = "http" ] \
     && [ "$RECONCILE_CODE" -ge 200 ] 2>/dev/null && [ "$RECONCILE_CODE" -lt 300 ]; then
    RECONCILE_LEG_OK=1
    log "reconcile ride-along OK ($RECONCILE_CODE took ${RECONCILE_ELAPSED}s)"
    resolve_global RECONCILE_FAILED "Resolved — the reconcile leg answered 2xx ($RECONCILE_CODE)."
  else
    RECONCILE_BODY_SAFE="$(redact_truncate "$RECONCILE_BODY" 300)"
    log "reconcile ride-along FAILED (HTTP $RECONCILE_CODE curl_rc=$RECONCILE_RC shape=$RECONCILE_SHAPE took ${RECONCILE_ELAPSED}s): $RECONCILE_BODY_SAFE"
    RECONCILE_ALERT_BODY="the hourly reconcile did not complete: HTTP ${RECONCILE_CODE}, curl exit ${RECONCILE_RC}, shape=${RECONCILE_SHAPE}, after ${RECONCILE_ELAPSED}s on POST /v1/internal/reconcile. Response: ${RECONCILE_BODY_SAFE}"
    if [ "$RECONCILE_SHAPE" = "driver_timeout" ]; then
      RECONCILE_ALERT_BODY="$RECONCILE_ALERT_BODY The driver's own -m 120 ceiling was hit; the reconcile may still be running server-side."
    fi
    if [ "$RECONCILE_CODE" = "504" ]; then
      RECONCILE_ALERT_BODY="$RECONCILE_ALERT_BODY HTTP 504 is a gateway timeout — an over-budget answer, not a general control-plane outage; the reconcile may still be running server-side."
    fi
    file_alert RECONCILE_FAILED "[DR] RECONCILE_FAILED — the hourly reconcile did not complete" "$RECONCILE_ALERT_BODY" ""
    RECONCILE_FAILED=1
  fi
  # #11154: reset the skip counter and auto-resolve RIDE_ALONG_UNVERIFIED ONLY
  # when BOTH legs actually executed and succeeded (the #4612 evidence gate).
  ride_along_record_success "$PURGE_LEG_OK" "$RECONCILE_LEG_OK"
else
  # #5028: name the ACTUAL status. This branch covers FOUR distinct causes
  # (already_running, driver_timeout, empty_response, transport_error);
  # asserting a held lock for all of them sent an investigation after a stale
  # lock that did not exist (0 of 14 sampled runs reported already_running, and
  # /status.lock was null). A non-lock skip is not a lock.
  # #4612: a skip gathers NO leg evidence, so it neither files nor resolves —
  # say so, so an incident left open across skipped runs is auditable.
  log "sweep skipped (status=$RUN_STATUS_SAFE) — skipping purge/reconcile ride-along; leaving PURGE_FAILED/RECONCILE_FAILED unchanged (no leg evidence was gathered)"
  # #11154: a single transient skip stays green, but the skip is counted
  # durably and escalates to RIDE_ALONG_UNVERIFIED once the streak reaches
  # RIDE_ALONG_MAX_SKIP_RUNS. Never resolves on a skip.
  ride_along_record_skip "$RUN_STATUS_SAFE"
fi

# ── 5. driver heartbeat (carries r2_ok so the R2_DOWN signal is auditable) ──
# jq-built body (security review): a `status` string from an arbitrary API
# response must not be interpolated into raw JSON.
# #12135 (review P2): with the aws CLI missing, R2 was NEVER PROBED, so `false`
# here would publish a reachability measurement this run explicitly refused to
# make — its own preflight says the state is UNKNOWN and its R2_DOWN filing is
# refused for exactly that reason. `null` is the honest value for "not measured";
# nothing keys off the boolean (the `r2_ok` on `/status` is the WATCHER's own
# probe, and this one is carried for audit: `tortoise/hosted_api.py` stores the
# body verbatim and surfaces only the driver's `ran_at`).
if [ "$AWS_CLI_MISSING" = "1" ]; then r2_ok=null; else r2_ok=$([ "$R2_OK" = "1" ] && echo true || echo false); fi
# #12264: the heartbeat's `status` is the value the DRIVER publishes for its run —
# which may be the app's own `.status` (stringified when it is not a string) or a
# driver-derived token for a body that carried none. It is the driver's record, not a
# claim about what the app said, so the derived value belongs here even when the body
# was unreadable; the operator-facing log line is where that distinction must show.
curl -sS -m 20 -X POST -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d "$(jq -nc --arg rid "$(date +%s)" --arg s "$RUN_STATUS_SAFE" --argjson ok "$r2_ok" '{run_id:$rid,status:$s,r2_ok:$ok}')" \
  "${API}/v1/internal/driver/heartbeat" >/dev/null 2>&1 || true

# ── 6. self-heal ────────────────────────────────────────────────────────────
# Evidence-tiered, because a no-coverage sweep does NOT prove the same things
# as a real backup:
#   * APP_DOWN + the resolved SWEEP_CONFIG_ERROR/SWEEP_OFF_STALE clear on ANY
#     completed /status + sweep round trip — the app answered.
#   * R2_UNLISTABLE clears only when the driver's WHOLE-POOL measurement is
#     clean this run (preflight OK + storage_error clear + R2_LIST_OK=1) —
#     evidence, not inference (#3147). R2_DOWN is NOT resolved here: it is the
#     WATCHER-owned reachability tier, and `resolve_global` refuses it; the
#     driver's passing preflight is not the watcher's evidence anyway.
#   * WATCHER_DOWN clears on WATCHER evidence: a fresh .watcher heartbeat read
#     this run. #2796: the pre-fix code treated `no_teams` as healthy and
#     closed a WATCHER_DOWN it had just filed because it keyed off the sweep
#     status instead of the heartbeat.
#   * SWEEP_NO_COVERAGE clears only on a run that actually backed up.
# #2411: "degraded" (per-graph errors with ≥1 graph backed up) still PROVES
# the watcher/R2 are up — it self-heals like backed_up.
case "$RUN_STATUS" in
  backed_up|degraded|no_teams|no_eligible_teams|no_work) SWEEP_COMPLETED=1 ;;
  *) SWEEP_COMPLETED=0 ;;
esac
if [ "$SWEEP_COMPLETED" = "1" ]; then
  for kind in APP_DOWN SWEEP_CONFIG_ERROR SWEEP_OFF_STALE; do
    resolve_global "$kind" "Resolved — the app answered (/status + sweep completed, status=$RUN_STATUS_SAFE)."
  done
  # R2_UNLISTABLE is cleared only when the driver's whole-pool measurement is
  # clean this run (review R1/R3): a sweep that "completes" with R2_OK=0
  # (head-bucket failed) must not close it — that would re-file and re-close on
  # every run forever. Review R3: a non-null storage_error also proves the
  # app-side storage is still broken — never close on that run. #3147: the kind
  # is the driver-owned LISTING tier; the unreachable tier (R2_DOWN) belongs to
  # the watcher and is deliberately not touched here.
  if [ "$R2_OK" = "1" ] && [ -z "$STORAGE_ERR" ] && [ "$R2_LIST_OK" = "1" ]; then
    resolve_global R2_UNLISTABLE "Resolved — the storage answered and the whole pool was measured (R2 preflight + listing OK + sweep completed, status=$RUN_STATUS_SAFE)."
  else
    log "self-heal: R2/storage evidence is not clean this run — leaving R2_UNLISTABLE open"
  fi
fi
# WATCHER_DOWN self-heals only on WATCHER EVIDENCE (a real boolean .watcher
# block read this run) — review R3 + R2b: a missing/malformed block is not
# evidence the daemon is alive, so it must not close an open WATCHER_DOWN.
if [ "$WATCHER_MEASURED" = "1" ] && [ "$WATCHER_STALE" != "1" ]; then
  resolve_global WATCHER_DOWN "Resolved — the watcher heartbeat is fresh."
elif [ "$WATCHER_MEASURED" != "1" ]; then
  log "self-heal: watcher block unmeasurable — leaving WATCHER_DOWN unchanged"
fi
if [ "$RUN_STATUS" = "backed_up" ] || [ "$RUN_STATUS" = "degraded" ]; then
  resolve_global SWEEP_NO_COVERAGE "Resolved — sweep succeeded ($RUN_STATUS_SAFE)."
  # ⛔ review C4: `resolve_global` is a no-op while the CLI is missing (it must not
  # delete the R2 sentinel or persist a recovery window off unmeasured evidence),
  # so the unconditional line below claimed closes that did not happen — in a RED
  # run, seven "leaving … unchanged" lines were followed by "closed open
  # incidents for a healthy run". Report what actually happened.
  if [ "$AWS_CLI_MISSING" = "1" ]; then
    log "self-heal: incidents left UNCHANGED — the aws CLI is missing, so nothing could be closed this run"
  else
    log "self-heal: closed open incidents for a healthy run"
  fi
fi

# #12135: the undeclared-dependency arm reports FIRST among the terminal arms,
# because a missing CLI is the CAUSE of every other leg being unverifiable this
# run (nothing could be filed or resolved), and `finish()` would only say "a
# broken pipeline was detected". The other terminal arms below still run in their
# own right when this is not the cause.
if [ "$AWS_CLI_MISSING" = "1" ]; then
  # Review C5: "backups are NOT the part that failed" was a CATEGORICAL claim, and
  # this arm is reached before the NO_COVERAGE one below — so a run whose sweep
  # really did fail ended on a line denying the fault its own output had just
  # measured (and the `sweep backed up nothing` arm never ran, because this exit
  # came first). State what was measured.
  #
  # Review C6: the first fix still GUESSED from `RUN_STATUS`, and guessed wrong for
  # every shape whose status implies no coverage fault — `degraded` is `backed_up`
  # with per-graph errors (the `backed_up|degraded)` case arm takes
  # `backed_up|degraded ;;` and leaves
  # NO_COVERAGE=0, suite cases 31a/46 pin that), and `already_running` with a fresh
  # stamp and `driver_timeout` with a fresh completed sweep are equally silent. So
  # a healthy-backups run ended by inventing a coverage fault — the mirror of the
  # defect C5 fixed. Key on the driver's OWN measured flag instead: `$NO_COVERAGE`
  # is 1 exactly when a `file_alert SWEEP_NO_COVERAGE` was attempted this run.
  if [ "$NO_COVERAGE" = "1" ]; then
    # #12135 review round 4 (F1a): `transport_error` reaches NO_COVERAGE=1
    # unconditionally, and the other no-report statuses reach it from their own
    # unmeasured shapes — so "the sweep leg ran" was still being claimed, in THIS
    # branch, for a run whose own log said "sweep skipped". Split on the driver's
    # classification instead of asserting the leg ran.
    if [ "$SWEEP_REPORT_READ" = "0" ]; then
      # #12135 review round 7 (cycle-5 note 1): the F1d comment belongs to the
      # NO_COVERAGE=0 arm (the `elif [ "$SWEEP_REPORT_READ" = "0" ]` below), NOT
      # here — this branch is gated on
      # NO_COVERAGE=1, so a comment saying "no coverage fault was recorded
      # (NO_COVERAGE=0)" would be exactly backwards, and a later lane trusting it
      # could "restore" the line below to deny a coverage fault this run DID record:
      # the C5 defect direction, reintroduced by a comment. State this arm's own
      # truth: a coverage fault WAS recorded, off a run that read no report — so the
      # fault rests on the driver's own classification (the `RUN_STATUS` case arms
      # that reach this branch — `already_running`'s future/stale/unverifiable
      # sub-tests, `driver_timeout|empty_response`, `transport_error`, and the `*)`
      # catch-all — all of which set `NO_COVERAGE=1`), not on a sweep
      # result, and its incident could not be filed without the CLI.
      cli_scope="the sweep call returned NO report (status=$RUN_STATUS_SAFE), and a coverage fault was recorded — its SWEEP_NO_COVERAGE incident could not be filed while the CLI is missing"
    else
      # #12135 review round 6 (F2b): "a SECOND fault" is false for the three
      # zero-coverage statuses. Their coverage fault exists ONLY because R2_LIST_OK
      # was pinned to 0 by the missing client (`AWS_CLI_MISSING`) — it is the
      # missing CLI's own
      # consequence, not an independent second fault, and the incident body it would
      # have carried even blames ListObjects permissions. Attribution, in the
      # opposite direction from F2a.
      case "$RUN_STATUS" in
        no_teams|no_eligible_teams|no_work)
          cli_scope="the sweep leg ran (status=$RUN_STATUS_SAFE), but the pool it needs to judge coverage could not be measured without the CLI — so the fault recorded here is the missing CLI's own consequence, not a second fault, and its SWEEP_NO_COVERAGE incident could not be filed" ;;
        *)
          cli_scope="the sweep leg ran but also reported a coverage fault (status=$RUN_STATUS_SAFE) — a SECOND fault, and its SWEEP_NO_COVERAGE incident could not be filed while the CLI is missing" ;;
      esac
    fi
  elif [ "$SWEEP_REPORT_READ" = "0" ]; then
    # #12135 review round 4 (F1b): the NO_COVERAGE=0 arm for a run that read no
    # report at all — `already_running` with a usable stamp inside the driver-down
    # window (including the skew-clamped variant) reaches here, and
    # `driver_timeout`/`empty_response` with a fresh completed sweep. Their
    # future-stamp and stale-lock sub-tests set `NO_COVERAGE=1` and land in the
    # branch above instead. The generic arm below
    # claimed "the sweep leg ran too", which their own "sweep skipped" line and the
    # driver-side no-report arm both contradict. `driver_timeout` is included: its
    # fresh-stamp reading is about COVERAGE (the default arm's second clause, which
    # stays correct), not about whether a report was read — so the two clauses are
    # satisfiable at once, which is why this is its own branch and not a fifth case.
    # #12135 review round 5 (F1c): "no sweep leg completed" was itself false in
    # 100% of the shapes that reach this arm — `already_running` on a fresh stamp
    # logs `sweep lock held; last real sweep 5m ago — healthy` (the `LOCK_SKEW_NOTE`
    # log line in the held-lock arm), and
    # `driver_timeout`/`empty_response` on a fresh stamp log `the last COMPLETED
    # sweep was 5m ago` (the `SWEEP_CAUSE` log line in the timeout arm). A completed
    # sweep IS on record; what this run did
    # not get is a REPORT. (The third shape — no usable stamp + measured-empty pool
    # — cannot reach here while the CLI is missing, because R2_LIST_OK is pinned to
    # 0 and that forces a SWEEP_NO_COVERAGE filing.) Say what the run actually
    # lacks. Round 6 (F1d): the TRAILING clause was the same refuted claim one clause
    # later — every shape that reaches this arm carries a usable fresh completion age
    # (a no-stamp shape is forced to file SWEEP_NO_COVERAGE, because R2_LIST_OK is
    # pinned to 0), so "coverage is unmeasured" denied the very measurement the run
    # printed above. State what was not done instead.
    cli_scope="the sweep call returned NO report (status=$RUN_STATUS_SAFE), so this run read no sweep result — no coverage fault was recorded this run (the completion age it measured is named above)"
  else
    case "$RUN_STATUS" in
      backed_up)
        cli_scope="the sweep leg ran too, and backed up normally — backups are not the part that failed" ;;
      degraded)
        cli_scope="the sweep leg ran too: status=degraded (per-graph errors, at least one graph backed up) — coverage is not the part that failed" ;;
      *)
        cli_scope="the sweep leg ran too (status=$RUN_STATUS_SAFE) — no coverage fault was measured this run" ;;
    esac
  fi
  # review P2-1: this arm EXITS FIRST, so the PURGE_FAILED and RECONCILE_FAILED arms
  # below it never run — and `cli_scope` above accounts for SWEEP_NO_COVERAGE only.
  # A run whose purge leg failed therefore ended on a line asserting a complete
  # account of itself while silence covered an erasure-UNVERIFIED fault, whose own
  # incident could not be filed either (no CLI ⇒ no dedup object). Same class as C5:
  # the summary must not deny a fault the run just measured. Both flags are already
  # set by the time this arm runs (`file_alert PURGE_FAILED` / `RECONCILE_FAILED`),
  # so naming them here is the cheapest correct fix — moving the arm below them would
  # instead bury the CAUSE under two consequences of it.
  extra=""
  if [ "$PURGE_FAILED" = "1" ]; then
    extra="$extra The purge ride-along ALSO failed — erasure is UNVERIFIED this run, and its PURGE_FAILED incident could not be filed (no CLI ⇒ no dedup object); it is named here because that arm's own summary is never reached."
  fi
  if [ "$RECONCILE_FAILED" = "1" ]; then
    extra="$extra The reconcile ride-along ALSO failed — its RECONCILE_FAILED incident could not be filed; named here for the same reason."
  fi
  fail "RED: the aws CLI is missing on this runner, so this run could not measure R2, dedup, file or resolve any incident (#12135). $cli_scope.${extra} Fix: install the CLI (the workflow's 'Ensure the AWS CLI' step does it idempotently), then re-run."
  exit 1
fi
if [ "$PURGE_FAILED" = "1" ]; then
  fail "purge ride-along failed — erasure UNVERIFIED this run (see the PURGE_FAILED incident)"
  exit 1
fi

if [ "$RECONCILE_FAILED" = "1" ]; then
  fail "reconcile ride-along failed — see the RECONCILE_FAILED incident"
  exit 1
fi

if [ "$NO_COVERAGE" = "1" ]; then
  # #10234 review P2 (round 6): the shapes that carry NO REPORT must not be
  # summarised as "backed up nothing" — that is the claim this whole change
  # exists to stop making one layer up, and it is equally unmeasured here.
  case "$RUN_STATUS" in
    # Round 21 (fresh-context review): `already_running` belongs here too. The
    # held-lock arm reaches NO_COVERAGE from three unmeasured shapes (a FUTURE
    # stamp, an absent stamp, a stale stamp) and in none of them did the driver
    # receive a sweep report — the app answered `already_running`. Ending those
    # on "backed up nothing" re-makes one layer down exactly the claim this
    # change exists to stop making.
    driver_timeout|empty_response|transport_error|already_running)
      fail "no sweep report was read (status=$RUN_STATUS_SAFE) — see the SWEEP_NO_COVERAGE / POOL_STALE incidents" ;;
    *)
      # #12264: `error` is derived — a body that is not a JSON object carries no
      # report either, and this arm is the NORMAL path (the flag above is only read
      # while the CLI is missing). Same two sentences, split on what was read.
      if [ "$RUN_REPORTED" = "yes" ]; then
        fail "sweep backed up nothing (status=$RUN_STATUS_SAFE) — see the SWEEP_NO_COVERAGE incident"
      else
        # No "driver's own classification" here: for a non-string truthy
        # `.status` the published token came OFF THE WIRE (stringified by `tostring`),
        # so attributing it to the driver was the same overclaim the first log line
        # no longer makes (#12264 round 7).
        fail "no readable sweep report — the call's body carried no readable status (status=$RUN_STATUS_SAFE), so what it backed up is UNMEASURED — see the SWEEP_NO_COVERAGE incident"
      fi ;;
  esac
  exit 1
fi
log "done"
finish
